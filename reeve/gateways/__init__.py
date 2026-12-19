"""Gateways: platform adapters that plug external surfaces into the core.

Every gateway drives the same AgentLoop with the same approval guard and
differs only in how messages arrive and how the owner confirms risky
actions. See ARCHITECTURE.md — "Ядро одно, точки входа разные".
"""
