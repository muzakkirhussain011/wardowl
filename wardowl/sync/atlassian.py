"""From a person who signed in to your application to their account in Jira and Confluence Cloud.

`JiraACL` and `ConfluenceACL` name readers by Atlassian account id and group id, and a company's
sign-in knows neither. `AtlassianPeople` finds the account that belongs to an email address, and
the groups it is in, so that searches can use them::

    site = httpx.Client(auth=("indexer@example.com", api_token))
    admin = httpx.Client(headers={"Authorization": f"Bearer {organization_api_key}"})
    people = AtlassianPeople(site, "https://example.atlassian.net", admin, organization_id)

    def reader(subject):  # the person in Confluence, or None when they may not use it
        account = people.account(subject.attributes.get("email", ""))
        return None if account is None else people.in_confluence(account)

    authorizer = MappedAuthorizer(reader, AccessLevels(3).authorizer(), max_staleness=people.max_age)

Whoever controls the address gets the rights of the account that is found. Pass only an address that
your identity provider has verified, never one that people can type in themselves.

The address is looked up in the organization's administration API, since a site's own API shows an
address only when its owner made it public. Jira and Confluence are then asked separately whether
the account may use them, because someone who may use one can be named in the other.
"""

from __future__ import annotations

import re
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Iterable, Mapping
from typing import Any, TypeVar
from urllib.parse import urlsplit

from wardowl.authz import AuthorizationError
from wardowl.types import Subject

__all__ = ["AtlassianPeople"]

_ACCOUNT = re.compile(r"[0-9A-Za-z:_-]{1,128}")
_LOWER = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")
_GUEST = ("isGuest", "isExternalCollaborator", "externalCollaborator")  # the last two are its older names
_ORGANIZATION = re.compile(r"[0-9A-Za-z-]{1,64}")
_PAGE = 50
_ADMIN = "https://api.atlassian.com/admin"
_REMEMBERED = 10_000  # people, for each question
_MOST = 100  # answers to one question: Atlassian's own limits end a list long before

T = TypeVar("T")


class _Gone(Exception):
    """HTTP 404."""


class AtlassianPeople:
    """Finds people's accounts and groups in Jira and Confluence Cloud.

    `client` is an `httpx.Client` or a `requests.Session` that carries the site's credentials, and
    `base_url` is the site's address: `"https://example.atlassian.net"`. With OAuth pass both
    `"https://api.atlassian.com/ex/jira/<cloud id>"` and, as `confluence_url`,
    `"https://api.atlassian.com/ex/confluence/<cloud id>/wiki"`. The credentials need Jira's global
    permission *Browse users and groups*.

    `admin_client` is another client, which sends the API key of your Atlassian organization as a
    bearer token, and `organization_id` is the id shown with that key. Only `account` uses them:
    leave them out when your sign-in already knows people's account ids.

    Answers are kept for `max_age` seconds, 300 by default. Someone who loses an account or leaves a
    group can read what it gave them for that long. 0 asks every time.

    Every failure raises `AuthorizationError`, so a search that depends on it fails closed. The error
    names the request and the kind of failure, never the person. An HTTP client's own log may name
    their account: httpx writes the address of each request at the level INFO.
    """

    def __init__(
        self,
        client: Any,
        base_url: str,
        admin_client: Any = None,
        organization_id: str | None = None,
        *,
        confluence_url: str | None = None,
        class_prefix: str = "class:",
        max_age: float = 300.0,
    ) -> None:
        confluence_url = base_url.rstrip("/") + "/wiki" if confluence_url is None else confluence_url
        if any(urlsplit(url).scheme not in ("http", "https") for url in (base_url, confluence_url)):
            raise ValueError("base_url must be the site's address, such as https://example.atlassian.net")
        if (admin_client is None) != (organization_id is None):
            raise ValueError("admin_client and organization_id belong together: give both, or neither")
        if organization_id is not None and not _ORGANIZATION.fullmatch(organization_id):
            raise ValueError("organization_id is the id that Atlassian shows with the organization's API key")
        if not class_prefix:
            raise ValueError("class_prefix must be non-empty, to keep classes of users apart from groups")
        if isinstance(max_age, bool) or not isinstance(max_age, (int, float)) or not 0 <= max_age < float("inf"):
            raise ValueError("max_age is a number of seconds, zero or more")
        self.client = client
        self.admin_client = admin_client
        self.organization_id = organization_id
        self.base_url = base_url.rstrip("/")
        self.confluence_url = confluence_url.rstrip("/")
        self.class_prefix = class_prefix
        self.max_age = float(max_age)
        self._kept: dict[str, OrderedDict[str, tuple[float, Any]]] = {}
        self._lock = threading.Lock()

    def check(self, products: Iterable[str] = ("confluence", "jira")) -> None:
        """Raise `AuthorizationError` unless both credentials work and may look people up in `products`."""
        wanted = frozenset([products] if isinstance(products, str) else products)
        if not wanted or not wanted <= {"confluence", "jira"}:
            raise ValueError("products are confluence, jira or both")
        if self.admin_client is not None:
            try:
                self._search("nobody@wardowl.invalid")
            except AuthorizationError as exc:
                raise AuthorizationError(f"{exc}, asked with the organization's API key") from None
        if "confluence" in wanted:
            own = self._ask(f"{self.confluence_url}/rest/api/user/current", "user/current")
            if not isinstance(own, Mapping):
                raise _unexpected("user/current")
            if self._confluence(_account(own, "user/current")) is None:
                raise AuthorizationError("the credentials' own account has no licence for Confluence")
        if "jira" not in wanted:
            return
        answer = self._ask(f"{self.base_url}/rest/api/3/mypermissions", "mypermissions", permissions="USER_PICKER")
        try:
            allowed = answer["permissions"]["USER_PICKER"]["havePermission"]
        except (KeyError, TypeError):
            raise _unexpected("mypermissions") from None
        if allowed is not True:
            raise AuthorizationError("the credentials lack Jira's global permission Browse users and groups")

    def account(self, email: str) -> str | None:
        """The id of the one active account with this email address, or None.

        The address must be the same apart from A to Z and a to z, and verified: by Atlassian, or by
        the organization that owns its domain.
        """
        wanted = _address(email)
        if wanted is None:
            return None
        return self._remembered("account", wanted, lambda: self._search(wanted))

    def in_jira(self, account_id: str) -> Subject | None:
        """The account as a reader of Jira: its groups' ids, and `"class:logged-in"`. None without access to Jira."""
        return self._member("jira", account_id, self._jira)

    def in_confluence(self, account_id: str) -> Subject | None:
        """The account as a reader of Confluence: its groups' ids, and `"class:all-licensed-users"`.

        None without a licence for Confluence, which includes guests.
        """
        return self._member("confluence", account_id, self._confluence)

    # ---- the questions ----------------------------------------------------------------------------------

    def _search(self, wanted: str) -> str | None:
        if self.admin_client is None or self.organization_id is None:
            raise AuthorizationError("no administration API was given, which finds the account of an address")
        found: set[str] = set()
        cursor: str | None = None
        seen: set[str] = set()
        while len(seen) < _MOST:
            body = {"emails": [wanted], "limit": _PAGE} | ({} if cursor is None else {"cursor": cursor})
            answer = self._ask(
                f"{_ADMIN}/v2/orgs/{self.organization_id}/directories/-/users/search", "users/search", json=body
            )
            for user in self._entries(answer, "users/search", "data"):
                # Atlassian verified the address, or the account belongs to the company that owns its domain.
                sure = user.get("emailVerified") is True or user.get("claimStatus") == "managed"
                person = user.get("accountType") == "atlassian" and user.get("status") == "active"
                if _address(user.get("email")) == wanted and sure and person:
                    found.add(_account(user, "users/search"))
            links = answer.get("links")
            if links is not None and not isinstance(links, Mapping):
                raise _unexpected("users/search")
            cursor = (links or {}).get("next")
            if not cursor:
                return found.pop() if len(found) == 1 else None
            if not isinstance(cursor, str) or cursor in seen:
                raise _unexpected("users/search")
            seen.add(cursor)
        raise AuthorizationError("Atlassian's users/search did not come to an end")

    def _jira(self, account_id: str) -> Subject | None:
        try:
            user = self._ask(
                f"{self.base_url}/rest/api/3/user", "user", accountId=account_id, expand="applicationRoles"
            )
        except _Gone:
            return None
        if not isinstance(user, Mapping) or _account(user, "user") != account_id:
            raise _unexpected("user")
        if not _is_person(user):
            return None
        roles = user.get("applicationRoles")
        if not isinstance(roles, Mapping) or not isinstance(roles.get("items"), list):
            raise _unexpected("user")
        if not roles["items"]:
            return None
        listed = self._ask(f"{self.base_url}/rest/api/3/user/groups", "user/groups", accountId=account_id)
        groups = _names(self._entries(listed, "user/groups", None), "groupId")
        return Subject(account_id, groups | {self.class_prefix + "logged-in"})

    def _confluence(self, account_id: str) -> Subject | None:
        # Lists licensed people only, unless asked for guests as well.
        answer = self._ask(
            f"{self.confluence_url}/rest/api/search/user",
            "search/user",
            cql=f'user.accountid = "{account_id}"',
            limit=_PAGE,
        )
        allowed: list[bool] = []
        for result in self._entries(answer, "search/user", "results"):
            user = result.get("user")
            if not isinstance(user, Mapping):
                raise _unexpected("search/user")
            if _account(user, "search/user") == account_id:
                inactive = user.get("active") is False or user.get("accountStatus") not in (None, "active")
                person = user.get("accountType") == "atlassian" and not any(user.get(key) for key in _GUEST)
                allowed.append(person and not inactive)
        if not allowed or not all(allowed):
            return None
        groups: set[str] = set()
        seen = 0
        for _ in range(_MOST):
            answer = self._ask(
                f"{self.confluence_url}/rest/api/user/memberof",
                "user/memberof",
                accountId=account_id,
                start=seen,
                limit=200,
            )
            page = self._entries(answer, "user/memberof", "results")
            if not page:
                return Subject(account_id, groups | {self.class_prefix + "all-licensed-users"})
            groups |= _names(page, "id")
            seen += len(page)
        raise AuthorizationError("Atlassian's user/memberof did not come to an end")

    # ---- asking and remembering -------------------------------------------------------------------------

    def _member(self, product: str, account_id: str, ask: Callable[[str], Subject | None]) -> Subject | None:
        if not isinstance(account_id, str) or not _ACCOUNT.fullmatch(account_id):
            return None
        return self._remembered(product, account_id, lambda: ask(account_id))

    def _remembered(self, question: str, key: str, ask: Callable[[], T]) -> T:
        now = time.monotonic()  # before the first request: what is read is at least this new
        with self._lock:
            kept = self._kept.setdefault(question, OrderedDict())
            found = kept.get(key)
        if found is not None and now - found[0] < self.max_age:
            answer: T = found[1]
            return answer
        answer = ask()
        with self._lock:
            kept[key] = (now, answer)
            kept.move_to_end(key)
            while len(kept) > _REMEMBERED:
                kept.popitem(last=False)
        return answer

    def _ask(self, url: str, name: str, json: Mapping[str, Any] | None = None, **params: str | int) -> Any:
        """The JSON at `url`. The client's own errors can quote the address, and so the person. Replace them."""
        status: int | None = None
        headers = {"Accept": "application/json"}
        try:
            if json is None:
                response = self.client.get(url, params=params, headers=headers)
            else:
                response = self.admin_client.post(url, json=json, headers=headers)
            if getattr(response, "history", None):
                raise AuthorizationError("it sent the request on to another address")
            status = response.status_code
            body = response.json() if status == 200 else None
        except Exception as exc:
            # wardowl's own client, which the command uses, names the kind of failure and nothing else.
            failure = str(exc) if isinstance(exc, AuthorizationError) else type(exc).__name__
            raise AuthorizationError(f"Atlassian's {name} could not be read: {failure}") from None
        if status == 404 and name == "user":
            raise _Gone
        if status != 200:
            raise AuthorizationError(f"Atlassian's {name} answered with HTTP {status}")
        return body

    def _entries(self, body: Any, name: str, key: str | None) -> list[Mapping[str, Any]]:
        """The list in an answer, under `key` unless the answer is the list."""
        if key is not None:
            body = body.get(key) if isinstance(body, Mapping) else None
        if not isinstance(body, list) or not all(isinstance(entry, Mapping) for entry in body):
            raise _unexpected(name)
        return body


def _unexpected(name: str) -> AuthorizationError:
    return AuthorizationError(f"Atlassian's {name} answered in a form this version does not know")


def _address(value: Any) -> str | None:
    """An email address in lower case, or None when it is none.

    Only A to Z are changed. Python's `lower` and `casefold` also turn some other letters into
    plain ones, such as the Kelvin sign into "k" and "ß" into "ss", which are other people's addresses.
    """
    if not isinstance(value, str) or "@" not in value or any(c.isspace() for c in value):
        return None
    return value.translate(_LOWER)


def _account(user: Mapping[str, Any], name: str) -> str:
    account = user.get("accountId")
    if not isinstance(account, str) or not _ACCOUNT.fullmatch(account):
        raise _unexpected(name)
    return account


def _is_person(user: Mapping[str, Any]) -> bool:
    return user.get("active") is True and user.get("accountType") == "atlassian"


def _names(groups: list[Mapping[str, Any]], key: str) -> set[str]:
    """The groups' ids. Atlassian may leave one out, and a group without an id gives nothing."""
    return {group[key] for group in groups if isinstance(group.get(key), str) and group[key].strip()}
