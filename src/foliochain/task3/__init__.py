"""Task 3: the monthly processing graph (LangGraph), the folio-tools MCP server and the LangChain tool loader.

:func:`latest_report` finds the latest complete report revision of a month (shared with the Q&A agent, #10).
"""

from foliochain.task3.report import ReportRevision, latest_report

__all__ = ["ReportRevision", "latest_report"]
