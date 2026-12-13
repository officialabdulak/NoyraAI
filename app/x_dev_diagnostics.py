"""Compatibility shim for the removed X Developer Diagnostics bot.

The runtime and its lifecycle have been removed. This inert symbol remains
only because app.bot still imports it; it starts no bot and reads no token.
"""

x_dev_diagnostics_runtime = None
