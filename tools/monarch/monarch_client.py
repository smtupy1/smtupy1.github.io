"""
Minimal Monarch Money API client.

Monarch has no public/documented API, but its web app talks to a GraphQL
endpoint that accepts a long-lived token. That is what this client uses:

  POST https://api.monarchmoney.com/auth/login/   -> { "token": "..." }
  POST https://api.monarchmoney.com/graphql       -> Authorization: Token <token>

Only `requests` is required. `pyotp` is optional and only used if you hand
over a TOTP secret so logins can run unattended.
"""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional

import requests

BASE_URL = "https://api.monarchmoney.com"
LOGIN_URL = f"{BASE_URL}/auth/login/"
GRAPHQL_URL = f"{BASE_URL}/graphql"

DEFAULT_SESSION_FILE = Path.home() / ".monarch" / "session.json"


class MonarchError(Exception):
    """Any failure talking to Monarch."""


class MFARequired(MonarchError):
    """Login needs a second factor. `detail` carries Monarch's raw response."""

    def __init__(self, message: str, detail: Any = None):
        super().__init__(message)
        self.detail = detail


class MonarchClient:
    def __init__(
        self,
        token: Optional[str] = None,
        session_file: Path | str = DEFAULT_SESSION_FILE,
        timeout: int = 30,
    ) -> None:
        self.session_file = Path(session_file)
        self.timeout = timeout
        self.token = token
        self._http = requests.Session()
        self._http.headers.update(
            {
                "Accept": "application/json",
                "Content-Type": "application/json",
                "Client-Platform": "web",
                "User-Agent": "monarch-budget-tools/1.0",
            }
        )
        if token:
            self._apply_token(token)

    # ---------- auth ----------

    def _apply_token(self, token: str) -> None:
        self.token = token
        self._http.headers["Authorization"] = f"Token {token}"

    def load_session(self) -> bool:
        """Load a saved token. Returns False if there isn't one."""
        env_token = os.environ.get("MONARCH_TOKEN")
        if env_token:
            self._apply_token(env_token)
            return True
        if not self.session_file.exists():
            return False
        data = json.loads(self.session_file.read_text())
        token = data.get("token")
        if not token:
            return False
        self._apply_token(token)
        return True

    def save_session(self) -> None:
        if not self.token:
            raise MonarchError("No token to save; log in first.")
        self.session_file.parent.mkdir(parents=True, exist_ok=True)
        self.session_file.write_text(json.dumps({"token": self.token}))
        # Token is a full-access credential -- keep it owner-readable only.
        self.session_file.chmod(stat.S_IRUSR | stat.S_IWUSR)

    def delete_session(self) -> None:
        if self.session_file.exists():
            self.session_file.unlink()

    def login(
        self,
        email: str,
        password: str,
        mfa_code: Optional[str] = None,
        totp_secret: Optional[str] = None,
    ) -> str:
        """
        Log in and return a token.

        Monarch answers 403 when it wants a second factor. Pass either a
        one-time `mfa_code` or a `totp_secret` to generate one.
        """
        payload: Dict[str, Any] = {
            "username": email,
            "password": password,
            "trusted_device": True,
            "supports_mfa": True,
        }

        if totp_secret and not mfa_code:
            try:
                import pyotp
            except ImportError as exc:
                raise MonarchError(
                    "totp_secret given but pyotp is not installed (pip install pyotp)."
                ) from exc
            mfa_code = pyotp.TOTP(totp_secret.replace(" ", "")).now()

        if mfa_code:
            # Monarch accepts both authenticator and emailed codes in this field.
            payload["totp"] = mfa_code

        resp = self._http.post(LOGIN_URL, json=payload, timeout=self.timeout)

        if resp.status_code == 403:
            raise MFARequired(
                "Monarch requires a second factor. Re-run with --mfa-code "
                "(authenticator app, or the code Monarch emails you).",
                detail=_safe_json(resp),
            )
        if resp.status_code != 200:
            raise MonarchError(
                f"Login failed (HTTP {resp.status_code}): {_safe_json(resp)}"
            )

        token = resp.json().get("token")
        if not token:
            raise MonarchError(f"Login succeeded but no token returned: {resp.text}")
        self._apply_token(token)
        return token

    # ---------- graphql core ----------

    def gql(
        self,
        operation: str,
        query: str,
        variables: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        if not self.token:
            raise MonarchError("Not authenticated. Call login() or load_session().")

        resp = self._http.post(
            GRAPHQL_URL,
            json={
                "operationName": operation,
                "query": query,
                "variables": variables or {},
            },
            timeout=self.timeout,
        )

        if resp.status_code in (401, 403):
            raise MonarchError(
                f"Auth rejected (HTTP {resp.status_code}). Your token is likely "
                f"expired -- run `login` again. Response: {_safe_json(resp)}"
            )
        if resp.status_code != 200:
            raise MonarchError(
                f"{operation} failed (HTTP {resp.status_code}): {_safe_json(resp)}"
            )

        body = resp.json()
        if body.get("errors"):
            raise MonarchError(f"{operation} returned errors: {body['errors']}")
        return body["data"]

    # ---------- reads ----------

    def get_me(self) -> Dict[str, Any]:
        return self.gql(
            "Common_GetMe",
            """
            query Common_GetMe {
              me { id name email __typename }
            }
            """,
        )["me"]

    def get_accounts(self) -> List[Dict[str, Any]]:
        return self.gql(
            "GetAccountsLite",
            """
            query GetAccountsLite {
              accounts {
                id displayName currentBalance isAsset includeInNetWorth
                isHidden transactionsCount
                type { name display __typename }
                __typename
              }
            }
            """,
        )["accounts"]

    def get_categories(self) -> List[Dict[str, Any]]:
        return self.gql(
            "GetCategories",
            """
            query GetCategories {
              categories {
                id name order isSystemCategory isDisabled
                group { id name type __typename }
                __typename
              }
            }
            """,
        )["categories"]

    def get_category_groups(self) -> List[Dict[str, Any]]:
        return self.gql(
            "ManageGetCategoryGroups",
            """
            query ManageGetCategoryGroups {
              categoryGroups { id name order type __typename }
            }
            """,
        )["categoryGroups"]

    def get_budgets(self, start_date: str, end_date: str) -> Dict[str, Any]:
        """
        start_date / end_date are "YYYY-MM-DD" and should be month boundaries.
        Returns planned vs actual per category and per category group.
        """
        return self.gql(
            "GetJointPlanningData",
            """
            query GetJointPlanningData($startDate: Date!, $endDate: Date!) {
              budgetData(startMonth: $startDate, endMonth: $endDate) {
                monthlyAmountsByCategory {
                  category { id __typename }
                  monthlyAmounts {
                    month plannedCashFlowAmount actualAmount remainingAmount
                    __typename
                  }
                  __typename
                }
                monthlyAmountsByCategoryGroup {
                  categoryGroup { id __typename }
                  monthlyAmounts {
                    month plannedCashFlowAmount actualAmount remainingAmount
                    __typename
                  }
                  __typename
                }
                __typename
              }
            }
            """,
            {"startDate": start_date, "endDate": end_date},
        )["budgetData"]

    _TRANSACTIONS_QUERY = """
      query GetTransactionsList(
        $offset: Int, $limit: Int,
        $filters: TransactionFilterInput, $orderBy: TransactionOrdering
      ) {
        allTransactions(filters: $filters) {
          totalCount
          results(offset: $offset, limit: $limit, orderBy: $orderBy) {
            id amount pending date hideFromReports notes isRecurring
            needsReview isSplitTransaction
            category { id name __typename }
            merchant { id name __typename }
            account { id displayName __typename }
            __typename
          }
          __typename
        }
      }
    """

    def iter_transactions(
        self,
        start_date: Optional[str] = None,
        end_date: Optional[str] = None,
        page_size: int = 100,
        **filters: Any,
    ) -> Iterator[Dict[str, Any]]:
        """Yield every transaction in the range, paging through the API."""
        f: Dict[str, Any] = {"search": "", "categories": [], "accounts": [], "tags": []}
        if bool(start_date) != bool(end_date):
            raise MonarchError("Pass both start_date and end_date, or neither.")
        if start_date and end_date:
            f["startDate"] = start_date
            f["endDate"] = end_date
        f.update({k: v for k, v in filters.items() if v is not None})

        offset = 0
        while True:
            data = self.gql(
                "GetTransactionsList",
                self._TRANSACTIONS_QUERY,
                {"offset": offset, "limit": page_size, "orderBy": "date", "filters": f},
            )["allTransactions"]

            results = data["results"]
            if not results:
                return
            yield from results

            offset += len(results)
            if offset >= data["totalCount"]:
                return

    def get_transactions(self, **kwargs: Any) -> List[Dict[str, Any]]:
        return list(self.iter_transactions(**kwargs))

    # ---------- writes ----------

    def set_budget_amount(
        self,
        amount: float,
        category_id: Optional[str] = None,
        category_group_id: Optional[str] = None,
        start_date: Optional[str] = None,
        apply_to_future: bool = False,
    ) -> Dict[str, Any]:
        """
        Set a monthly budget. Pass exactly one of category_id / category_group_id.
        An amount of 0 clears the budget line.
        """
        if (category_id is None) == (category_group_id is None):
            raise MonarchError("Pass exactly one of category_id or category_group_id.")
        if start_date is None:
            from datetime import date

            start_date = date.today().replace(day=1).isoformat()

        return self.gql(
            "Common_UpdateBudgetItem",
            """
            mutation Common_UpdateBudgetItem($input: UpdateOrCreateBudgetItemMutationInput!) {
              updateOrCreateBudgetItem(input: $input) {
                budgetItem { id budgetAmount __typename }
                __typename
              }
            }
            """,
            {
                "input": {
                    "startDate": start_date,
                    "timeframe": "month",
                    "categoryId": category_id,
                    "categoryGroupId": category_group_id,
                    "amount": amount,
                    "applyToFuture": apply_to_future,
                }
            },
        )

    def update_transaction(
        self,
        transaction_id: str,
        category_id: Optional[str] = None,
        merchant_name: Optional[str] = None,
        notes: Optional[str] = None,
        hide_from_reports: Optional[bool] = None,
        needs_review: Optional[bool] = None,
    ) -> Dict[str, Any]:
        payload: Dict[str, Any] = {"id": transaction_id}
        if category_id is not None:
            payload["category"] = category_id
        if merchant_name is not None:
            payload["name"] = merchant_name
        if notes is not None:
            payload["notes"] = notes
        if hide_from_reports is not None:
            payload["hideFromReports"] = bool(hide_from_reports)
        if needs_review is not None:
            payload["needsReview"] = bool(needs_review)

        data = self.gql(
            "Web_TransactionDrawerUpdateTransaction",
            """
            mutation Web_TransactionDrawerUpdateTransaction($input: UpdateTransactionMutationInput!) {
              updateTransaction(input: $input) {
                transaction {
                  id amount date notes hideFromReports needsReview
                  category { id name __typename }
                  merchant { id name __typename }
                  __typename
                }
                errors { message code __typename }
                __typename
              }
            }
            """,
            {"input": payload},
        )
        _raise_payload_errors(data["updateTransaction"], "update_transaction")
        return data["updateTransaction"]["transaction"]

    def delete_category(
        self, category_id: str, move_to_category_id: Optional[str] = None
    ) -> bool:
        """
        Delete a category. If move_to_category_id is given, its transactions
        are reassigned there instead of being left uncategorized.
        """
        data = self.gql(
            "Web_DeleteCategory",
            """
            mutation Web_DeleteCategory($id: UUID!, $moveToCategoryId: UUID) {
              deleteCategory(id: $id, moveToCategoryId: $moveToCategoryId) {
                deleted
                errors { message code __typename }
                __typename
              }
            }
            """,
            {"id": category_id, "moveToCategoryId": move_to_category_id},
        )
        result = data["deleteCategory"]
        if not result.get("deleted"):
            _raise_payload_errors(result, "delete_category")
            raise MonarchError(f"Category {category_id} was not deleted.")
        return True

    def create_category(
        self, name: str, group_id: str, rollover_enabled: bool = False
    ) -> Dict[str, Any]:
        data = self.gql(
            "Web_CreateCategory",
            """
            mutation Web_CreateCategory($input: CreateCategoryInput!) {
              createCategory(input: $input) {
                category { id name order __typename }
                errors { message code __typename }
                __typename
              }
            }
            """,
            {
                "input": {
                    "name": name,
                    "group": group_id,
                    "rolloverEnabled": rollover_enabled,
                }
            },
        )
        _raise_payload_errors(data["createCategory"], "create_category")
        return data["createCategory"]["category"]


def _raise_payload_errors(payload: Dict[str, Any], op: str) -> None:
    errors = payload.get("errors")
    if errors:
        raise MonarchError(f"{op} failed: {errors}")


def _safe_json(resp: requests.Response) -> Any:
    try:
        return resp.json()
    except ValueError:
        return resp.text[:500]
