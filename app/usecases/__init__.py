"""Use cases: what a person can do, whatever they do it from.

Each use case takes the person acting and plain values, checks they may do it, changes
the business objects through app/services, writes the audit record and commits. It
knows nothing of HTTP or HTML, so the web pages, the worker, Hunter's tools and a
future JSON API or MCP server can all call the same one. Routes translate a request
into a call and the result (or the error) into a page.
"""
