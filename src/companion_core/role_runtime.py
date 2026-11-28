"""Role entry points. Platform pollers submit input and the timer selects durable work."""

from .errors import AssistantError


class RoleRuntime:
    def __init__(self, core):
        self.core = core
        self.cores = None

    async def react(self, trigger, *, event=None, adapter=None, cores=None, combine_recipients=False):
        core = self.core
        run = core.guard()
        if trigger == "message":
            return await core.respond(event, run)
        if run["read_only"] or run.get("reply_test"):
            return
        if trigger == "reminder":
            from .reminder_runner import tick

            return await tick(core, adapter)
        if trigger == "matter":
            from .matter_runner import tick

            return await tick(core, adapter, cores, combine_recipients=combine_recipients)
        if trigger == "public_timer":
            return await adapter.public_wake(core)
        raise AssistantError("role_trigger", "未知的角色事件")

    async def wake(self, adapter, cores, *, combine_recipients=False):
        """Pick the earliest ready item across typed stores. Old reminder IDs and receipts stay authoritative."""
        now = self.core.clock().timestamp()
        from . import context_workspace, reply_pipeline, role_matters
        config = context_workspace.revision(self.core.store)["config"]
        with self.core.store.db() as db:
            matter = role_matters.next_due(self.core.store, db, adapter.platform, adapter.account, now, config)
            available = [(matter["wake"], matter["id"], "matter")] if matter else []
            if reply_pipeline.enabled(config, "reminder"):
                reminder = db.execute("SELECT GREATEST(due,wake_after),id FROM role_reminders WHERE platform=? "
                    "AND account=? AND GREATEST(due,wake_after)<=? AND status IN ('pending','processing') "
                    "ORDER BY GREATEST(due,wake_after),id LIMIT 1", (adapter.platform, adapter.account, now)).fetchone()
                if reminder:
                    available.append((*reminder, "reminder"))
        if available:
            await self.react(min(available)[2], adapter=adapter, cores=cores, combine_recipients=combine_recipients)
