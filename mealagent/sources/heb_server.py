"""Run the texas-grocery-mcp server with two fixes.

HEB rotates the ids of its GraphQL queries when it updates its site, and the
server's built-in ids then fail ("Persisted query hash ... is no longer
valid"). Ids recorded from heb.com's own pages (heb_session.capture_queries,
the page's "Fix HEB connection") replace them.

The server treats any search page that mentions "incapsula" as a blocked
request and returns no products. heb.com includes an Imperva script
(/_Incapsula_Resource) on some ordinary results pages, so searches failed at
random. A page that carries its product data (__NEXT_DATA__) is not a block.
"""
from texas_grocery_mcp.clients import graphql
from texas_grocery_mcp.server import main

from mealagent.sources.heb_session import saved_queries

graphql.PERSISTED_QUERIES.update(saved_queries())

_detect = graphql.HEBGraphQLClient._detect_security_challenge


def _detect_real_block(self, html: str) -> bool:
    return "__NEXT_DATA__" not in html and _detect(self, html)


graphql.HEBGraphQLClient._detect_security_challenge = _detect_real_block

if __name__ == "__main__":
    main()
