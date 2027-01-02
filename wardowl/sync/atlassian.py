"""From a person who signed in to your application to their account in Jira and Confluence Cloud.

`JiraACL` and `ConfluenceACL` name readers by Atlassian account id and group id, and a company's
sign-in knows neither. `AtlassianPeople` finds the account that belongs to an email address, and
the groups it is in, so that searches can use them::

    people = AtlassianPeople(client, "https://example.atlassian.net")

    def reader(subject):  # the person in Confluence, or None when they may not use it
        account = people.account(subject.attributes["email"])
        return None if account is None else people.in_confluence(account)

    authorizer = MappedAuthorizer(reader, AccessLevels(3).authorizer(), max_staleness=people.max_age)

Whoever controls the address controls the account that is found. Pass only an address that your
identity provider has verified, never one that people can type in themselves.

An account is found only when it shows the same address, apart from upper and lower case. A result of
Atlassian's search is no proof: it also matches display names, which people choose themselves.
Somebody who hides their address in their Atlassian profile is therefore not found.

Jira and Confluence are asked separately, because someone who may use one can be named in the other.
"""

from __future__ import annotations

import re
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Mapping
from typing import Any, TypeVar
from urllib.parse import urlsplit

from wardowl.authz import AuthorizationError
from wardowl.types import Subject

__all__ = ["AtlassianPeople"]

_ACCOUNT = re.compile(r"[0-9A-Za-z:_-]{1,128}")
_LOWER = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")
_GUEST = ("isGuest", "isExternalCollaborator", "externalCollaborator")  # the last two are its older names
_PAGE = 50
_MOST = 1000  # Atlassian's search gives no more than this, so a longer answer may be cut short
_REMEMBERED = 10_000  # people, for each question

T = TypeVar("T")


class _Gone(Exception):
    """HTTP 404."""


class AtlassianPeople:
    """Finds people's accounts and groups in Jira and Confluence Cloud.

    `client` is an `httpx.Client` or a `requests.Session` that carries the credentials, and
    `base_url` is the site's address: `"https://example.atlassian.net"`. With OAuth pass both
    `"https://api.atlassian.com/ex/jira/<cloud id>"` and, as `confluence_url`,
    `"https://api.atlassian.com/ex/confluence/<cloud id>/wiki"`.

    The credentials need Jira's global permission *Browse users and groups*. Without it Jira's search
    answers with an empty list, so nobody is found.

    Answers are kept for `max_age` seconds, 300 by default. Someone who loses an account or leaves a
    group can read what it gave them for that long. 0 asks every time.

    Every failure raises `AuthorizationError`, so a search that depends on it fails closed. The error
    names the request and the kind of failure, never the person. An HTTP client's own log may name
    them: httpx writes the address of each request at the level INFO.
    """

    def __init__(
        self,
        client: Any,
        base_url: str,
        *,
        confluence_url: str | None = None,
        class_prefix: str = "class:",
        max_age: float = 300.0,
    ) -> None:
        confluence_url = base_url.rstrip("/") + "/wiki" if confluence_url is None else confluence_url
        if any(urlsplit(url).scheme not in ("http", "https") for url in (base_url, confluence_url)):
            raise ValueError("base_url must be the site's address, such as https://example.atlassian.net")
        if not class_prefix:
            raise ValueError("class_prefix must be non-empty, to keep classes of users apart from groups")
        if isinstance(max_age, bool) or not isinstance(max_age, (int, float)) or not 0 <= max_age < float("inf"):
            raise ValueError("max_age is a number of seconds, zero or more")
        self.client = client
        self.base_url = base_url.rstrip("/")
        self.confluence_url = confluence_url.rstrip("/")
        self.class_prefix = class_prefix
        self.max_age = float(max_age)
        self._kept: dict[str, OrderedDict[str, tuple[float, Any]]] = {}
        self._lock = threading.Lock()

    def account(self, email: str) -> str | None:
        """The id of the one active account that shows this email address, or None."""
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
        found: set[str] = set()
        seen = 0
        while True:
            users = self._entries(
                self._ask(f"{self.base_url}/rest/api/3/user/search", query=wanted, startAt=seen, maxResults=_PAGE),
                "user/search",
            )
            if not users:
                return found.pop() if len(found) == 1 else None
            for user in users:
                if _address(user.get("emailAddress")) == wanted and _is_person(user):
                    found.add(_account(user, "user/search"))
            seen += len(users)
            if seen >= _MOST:
                raise AuthorizationError("Atlassian's user/search found too many people to tell them apart")

    def _jira(self, account_id: str) -> Subject | None:
        try:
            user = self._ask(f"{self.base_url}/rest/api/3/user", accountId=account_id, expand="applicationRoles")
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
        listed = self._ask(f"{self.base_url}/rest/api/3/user/groups", accountId=account_id)
        groups = _names(self._entries(listed, "user/groups"), "groupId")
        return Subject(account_id, groups | {self.class_prefix + "logged-in"})

    def _confluence(self, account_id: str) -> Subject | None:
        # Lists licensed people only, unless asked for guests as well.
        answer = self._ask(
            f"{self.confluence_url}/rest/api/search/user", cql=f'user.accountid = "{account_id}"', limit=_PAGE
        )
        licensed = False
        for result in self._results(answer, "search/user"):
            user = result.get("user")
            if not isinstance(user, Mapping):
                raise _unexpected("search/user")
            if _account(user, "search/user") == account_id and user.get("accountType") == "atlassian":
                licensed = not any(user.get(key) for key in _GUEST)
        if not licensed:
            return None
        groups: set[str] = set()
        seen = 0
        while True:
            answer = self._ask(
                f"{self.confluence_url}/rest/api/user/memberof", accountId=account_id, start=seen, limit=200
            )
            page = self._results(answer, "user/memberof")
            if not page:
                return Subject(account_id, groups | {self.class_prefix + "all-licensed-users"})
            groups |= _names(page, "id")
            seen += len(page)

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

    def _ask(self, url: str, **params: str | int) -> Any:
        """The JSON at `url`. The client's own errors can quote the address, and so the person. Replace them."""
        name = url.rsplit("/rest/api/", 1)[1].removeprefix("3/")
        status: int | None = None
        try:
            response = self.client.get(url, params=params, headers={"Accept": "application/json"})
            status = response.status_code
            body = response.json() if status == 200 else None
        except Exception as exc:
            raise AuthorizationError(f"Atlassian's {name} could not be read: {type(exc).__name__}") from None
        if status == 404 and name == "user":
            raise _Gone
        if status != 200:
            raise AuthorizationError(f"Atlassian's {name} answered with HTTP {status}")
        return body

    def _entries(self, body: Any, name: str) -> list[Mapping[str, Any]]:
        if not isinstance(body, list) or not all(isinstance(entry, Mapping) for entry in body):
            raise _unexpected(name)
        return body

    def _results(self, body: Any, name: str) -> list[Mapping[str, Any]]:
        if not isinstance(body, Mapping):
            raise _unexpected(name)
        return self._entries(body.get("results"), name)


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
