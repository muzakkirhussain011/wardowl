"""A process that starts just after a revocation, against a real SpiceDB with its default consistency.

300 people lose their access. One cache is told of it; another is created at that moment, as after a
restart, and is not told. Once SpiceDB's documented delay has passed, neither may still allow anyone.
Prints one JSON line; exit status 1 if any round leaves someone with revoked access.
"""

import json
import sys
import time

import services

from wardowl import CachingAuthorizer, Hit, Subject

PEOPLE, ROUNDS = 300, 5


def main() -> None:
    process = services.start("spicedb")
    for attempt in range(60):
        try:
            engine = services.SpiceDB()
            break
        except OSError:
            if attempt == 59:
                raise
            time.sleep(1)
    rounds = []
    for r in range(ROUNDS):
        people = [Subject(f"p{r}x{i}") for i in range(PEOPLE)]
        hit = [Hit("c", "t", 1.0, {"doc_id": f"round{r}"})]
        members = [(p.id, "member", f"group:round{r}") for p in people]
        engine.write([*members, (f"round{r}", "viewer", f"document:round{r}")])
        time.sleep(12)
        inner = engine.authorizer()
        told = CachingAuthorizer(inner, ttl=3600)
        before = sum(told.check(p, hit)[0] for p in people)
        engine.write([], members)
        told.invalidate()
        new = CachingAuthorizer(inner, ttl=3600)
        stale = sum(new.check(p, hit)[0] for p in people)  # SpiceDB's own delay: allowed for now
        time.sleep(inner.max_staleness + 1)
        rounds.append(
            {
                "before": before,
                "SpiceDB still allowed": stale,
                "SpiceDB allows later": sum(inner.check(p, hit)[0] for p in people),
                "told cache allows later": sum(told.check(p, hit)[0] for p in people),
                "new cache allows later": sum(new.check(p, hit)[0] for p in people),
            }
        )
    process.kill()
    print(json.dumps(rounds, indent=1))
    valid = all(r["before"] == PEOPLE for r in rounds) and any(r["SpiceDB still allowed"] for r in rounds)
    if not valid:
        raise SystemExit("not a valid test: nobody had access before, or SpiceDB never answered late")
    sys.exit(any(r["told cache allows later"] or r["new cache allows later"] for r in rounds))


if __name__ == "__main__":
    main()
