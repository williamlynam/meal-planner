"""Run the texas-grocery-mcp server with one fix to its bot-check detection.

The server treats any search page that mentions "incapsula" as a blocked
request and returns no products. heb.com includes an Imperva script
(/_Incapsula_Resource) on some ordinary results pages, so searches failed at
random. A page that carries its product data (__NEXT_DATA__) is not a block.
"""
from texas_grocery_mcp.clients import graphql
from texas_grocery_mcp.server import main

_detect = graphql.HEBGraphQLClient._detect_security_challenge


def _detect_real_block(self, html: str) -> bool:
    return "__NEXT_DATA__" not in html and _detect(self, html)


graphql.HEBGraphQLClient._detect_security_challenge = _detect_real_block

if __name__ == "__main__":
    main()
