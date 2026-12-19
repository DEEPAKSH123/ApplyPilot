"""Decoupled multi-agent job auto-apply pipeline for ApplyPilot.

Mirrors the YouTube Shorts multi-agent architecture (`D:\\Youtube agents`):
- Strict Pydantic contracts + atomic JSON handoffs (`contracts.py`)
- Unified WAL-mode SQLite lifecycle state machine + HITL gate (`lifecycle_db.py`)
- Agent 1: Funnel Analytics & Strategy Learner (`agent_analytics.py`)
- Agent 2: Fresh Job Scout (`agent_scout.py`)
- Agent 3: Application Pack Crafter (`agent_crafter.py`)
- Agent 4: Application Critic / Quality Gate (`agent_critic.py`)
- Agent 5a: Outreach Critic — critic only, never rewrites (`agent_outreach_critic.py`)
- Agent 5b: Outreach Optimizer (`agent_outreach_optimizer.py`)
- Agent 6: HITL-Gated Prefill & Apply Executor (`agent_applier.py`)
- Orchestrator: Lockfile, retries, rotating logs, two phases (`orchestrator.py`)
- Control Tower UI: Simple single-screen dashboard (`ui_server.py`)
"""

from applypilot.multi_agent.contracts import MULTI_AGENT_DIR

__all__ = ["MULTI_AGENT_DIR"]
