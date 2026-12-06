"""The portal as an MCP server, so a person's own assistant (Claude, ChatGPT or any MCP
client) can read the community's documents, calendar, reservations and duties as them.

This is an adapter, like the web pages: it turns a JSON-RPC request into a call to a
use case in app/usecases and the view it returns into a tool result. It never reaches
past the use cases to the services or the database models, so it can show nothing a
page wouldn't (tests/test_architecture.py checks that).
"""
