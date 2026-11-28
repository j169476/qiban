"""Trusted local fixture controller, deliberately outside the SSH command set."""

import argparse
import json

import dialogue_store as fixture

from companion_core import context_workspace, reply_preview


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    operations = parser.add_subparsers(dest="op", required=True)
    for op in ("database", "preview", "pause", "resume"):
        operations.add_parser(op)
    for op in ("grant", "revoke"):
        operations.add_parser(op).add_argument(
            "target", nargs="?", choices=fixture.TARGETS + fixture.GROUPS, default=fixture.SCOPE.target_id
        )
    send = operations.add_parser("send")
    send.add_argument("mode", choices=["confirm", "lost", "hold", "interrupt", "trace", "anchor", "route"])
    send.add_argument(
        "target", nargs="?", choices=fixture.TARGETS + fixture.GROUPS, default=fixture.SCOPE.target_id
    )
    send.add_argument("--text", help="Synthetic anchor, route or trace message")
    send.add_argument("--sender", choices=fixture.TARGETS, help="Author of a synthetic group message")
    send.add_argument("--mention", choices=fixture.TARGETS, help="Mentioned synthetic group member")
    config = operations.add_parser("target")
    config.add_argument("target", choices=fixture.TARGETS)
    config.add_argument("behavior", choices=("confirm", "silent", "hold", "lost", "interrupt"))
    operations.add_parser("role-log").add_argument("after", nargs="?", type=int, default=0)
    for op in ("replay", "inspect", "release"):
        operations.add_parser(op).add_argument("message")
    args = parser.parse_args()
    store = fixture.open_store()
    try:
        if args.op in ("grant", "revoke"):
            row = fixture.authorize(store, args.op == "grant", args.target)
            result = {"enabled": row["enabled"], "version": row["version"]}
        elif args.op == "send":
            result = fixture.submit(
                store, args.mode, args.target, text=args.text, sender=args.sender, mention=args.mention
            )
        elif args.op == "target":
            with fixture.connection() as db:
                db.execute(
                    "INSERT INTO lab_target_behavior(target,behavior) VALUES (%s,%s) "
                    "ON CONFLICT(target) DO UPDATE SET behavior=excluded.behavior,in_model=false",
                    (args.target, args.behavior),
                )
            result = {"target": args.target, "behavior": args.behavior}
        elif args.op == "role-log":
            with fixture.connection() as db:
                calls = db.execute(
                    "SELECT seq,stage,target,payload FROM lab_role_calls WHERE seq>%s ORDER BY seq LIMIT 100",
                    (args.after,),
                ).fetchall()
                targets = db.execute("SELECT * FROM lab_target_behavior ORDER BY target").fetchall()
                matters = db.execute(
                    "SELECT id,status,delivery FROM role_matters WHERE account=%s ORDER BY id",
                    (fixture.SCOPE.account_identity,),
                ).fetchall()
            result = {
                "calls": [{**r, "payload": json.loads(r["payload"])} for r in calls],
                "targets": targets,
                "matters": matters,
            }
        elif args.op in ("pause", "resume"):
            with store.lock:
                with store.db() as db:
                    store.set_state("linux-role-paused", args.op == "pause", db)
                    store.set_state("linux-role-resume", args.op == "resume", db)
                if args.op == "pause":
                    from dialogue_service import Host, Model, Transport

                    from companion_core.runtime import Companion

                    run = store.state(fixture.RUN_KEY, {})
                    if run:
                        core = Companion(
                            store, Model(), Host(run["owner"]), [Transport(store)], run_key=fixture.RUN_KEY
                        )
                        core.stop(generation=run["generation"])
            result = {"paused": args.op == "pause"}
        elif args.op == "replay":
            result = fixture.replay(args.message)
        elif args.op == "release":
            with fixture.connection() as db:
                updated = db.execute(
                    "UPDATE lab_messages SET released=true WHERE id=%s AND mode='hold' AND in_model",
                    (args.message,),
                ).rowcount
            result = {"released": updated == 1}
        elif args.op == "inspect":
            result = fixture.inspect_message(store, args.message)
        elif args.op == "preview":
            active = context_workspace.revision(store)
            settings = context_workspace.policy(store.read("companion")["data"], active)
            result = {
                "source": "synthetic",
                "scene": "private",
                "version": active["version"],
                "stages": reply_preview.stages(
                    active["config"], "private", settings, reply_capability=fixture.reply_capability()
                ),
            }
        else:
            with fixture.connection() as db:
                result = db.execute("""
                    SELECT current_database() AS database,current_user AS role,current_setting('server_version') AS version,
                           current_setting('listen_addresses') AS tcp_listeners,inet_server_addr() IS NULL AS unix_socket,
                           (SELECT rolsuper FROM pg_roles WHERE rolname=current_user) AS superuser,
                           (SELECT max(version) FROM schema_migrations) AS schema_version,
                           (SELECT count(*) FROM schema_migrations) AS migrations
                """).fetchone()
        print(json.dumps(result))
    finally:
        store.database.close()


if __name__ == "__main__":
    main()
