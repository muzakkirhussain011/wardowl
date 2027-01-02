"""The pass of `wardowl sync` against the model of a site that changes, fails and stops in the middle.

Every rule that is checked is in `sync_model`. More seeds: `python tests/test_sync_pass.py FIRST LAST`.
"""

from __future__ import annotations

import sys

import pytest
import sync_model as model

from wardowl.sync import AccessLevels
from wardowl.sync._command import copy
from wardowl.sync._sources import ConfluenceSource, JiraSource
from wardowl.sync._state import StateError, SyncState
from wardowl.sync.confluence import ConfluenceACL
from wardowl.sync.jira import JiraACL


def one_pass(client, store, folder):
    """What the command does, with the model's site and store in place of the real ones."""
    wiki = model.BASE + "/wiki"
    pages, issues = AccessLevels(model.CONFLUENCE_LEVELS), AccessLevels(model.JIRA_LEVELS)
    sources = [
        ConfluenceSource(ConfluenceACL(client, wiki), pages, model.SPACES, "confluence", wiki),
        JiraSource(JiraACL(client, model.BASE), issues, model.PROJECTS, "jira", model.BASE, comments=True),
    ]
    try:
        with SyncState(folder / "state", "a store") as state:
            reports = copy(sources, store, len(store.chunks), state, size=200, settings="model")
    except StateError:
        return 2
    return 0 if all(report.complete for report in reports.values()) else 1


@pytest.mark.parametrize("seed", range(24))
def test_what_is_stored_is_what_the_site_lets_each_person_read(seed):
    model.run_scenario(one_pass, seed)


def _tried(seed):
    try:
        return seed, None, model.run_scenario(one_pass, seed)
    except Exception as exc:
        return seed, f"{type(exc).__name__}: {exc}", None


if __name__ == "__main__":
    from concurrent.futures import ProcessPoolExecutor

    total, bad = model.Report(), 0
    with ProcessPoolExecutor() as pool:
        for number, problem, report in pool.map(_tried, range(int(sys.argv[1]), int(sys.argv[2])), chunksize=4):
            if problem is None:
                total += report
            else:
                bad += 1
                print(number, problem)
    print(total)
    sys.exit(f"{bad} seeds broke a rule" if bad else 0)
