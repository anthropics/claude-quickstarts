"""The crew on Claude Managed Agents, with the same steps, prompts, answer shapes, hooks and
jail as on the Agent SDK. Every tool is a custom tool that this job answers: each call passes the
same guard() and runs here, in the same jail, with no key in reach. Only the model runs on Claude Managed Agents.

    CREW_RUNTIME=managed python pipeline.py --repo . --base origin/main --head HEAD --out ../crew-out

query_managed() stands in for the Agent SDK's query(), so pipeline.ask() grants, meters and closes a
step the same way on both. The tools, the event stream, agents kept between runs and prices are in
managed_tools.py.
"""

# (a) An agent: the step's model and effort, the same system prompt, our tools and one answer tool
import asyncio
import re
from pathlib import Path

from anthropic import AsyncAnthropic

import managed_tools as kit
import repo
import sandbox

ACK = "Recorded. Reply with one word; the next message follows."  # a held answer's result
BESIDE = "Not run, because the answer was recorded first."  # a call made beside the answer
NUDGES, ANSWER_TRIES, ACK_MOST = (
    2,
    5,
    5,
)  # asks for a missing answer; tries at a valid one; acknowledging requests


def agent_spec(s):
    """What defines an agent. Its tools are fixed when it is made, but one session can answer in more
    than one shape (a finder lists findings, then proves them), so the answer tool takes the fields of
    every shape, and our code checks each answer against the step's own."""
    tools = [kit.custom_tool(name) for name in s["tools"]] + [
        kit.answer_tool([*repo.SHAPES.values(), s["schema"]])
    ]
    # one session commits with git, so it is not told that git fails here
    where = kit.WHERE + ("" if s.get("name") == "one_session" else kit.NOT_GIT)
    notes = [where] * bool(s["tools"]) + [kit.BUDGET_RULE]  # where it works, as the SDK's CLI says
    return {
        "model": {"id": s["model"], "effort": s.get("effort") or "medium"},
        "system": "\n\n".join(filter(None, [s["system"], *notes])),
        "tools": tools,
    }


# (b) A session for the step: a new one pinned to its agent, or its own again; then the first input
async def open_session(client, pr, step, s):
    """(session id, its state in this job: events seen, an answer or calls left waiting, its dollars).
    The service's own budget sits a little above the crew's grant, so the crew's cap stops first."""
    if close not in pr.closers:
        pr.closers.append(close)  # repo.finish() calls it at the end, however the run ends
    room, st = kit.above(s["grant"]), kit.SESSIONS.get(s["id"])
    same = st and (st["model"], st["effort"], st["tools"]) == (
        s["model"],
        s.get("effort"),
        tuple(s["tools"]),
    )
    if same and st["broken"]:  # calls may wait in it with no result: resumed, it would run blind
        raise sandbox.Stopped(
            f"{step}: its session stopped in an earlier step, so it is not resumed"
        )
    if same:
        spent = kit.cents((await client.beta.sessions.retrieve(s["id"])).usage)
        await client.beta.sessions.update(s["id"], budget=kit.budget(spent + room))
        return s["id"], st
    # Another model or effort needs a new session: a session's model is fixed. A session's tools can be
    # updated while it is idle, but the one change of tools here (a finder that looked with no tools goes
    # on to prove with them) also adds the system prompt's note on where it works, and a session's system
    # prompt is fixed too, so that also opens a new session.
    if st:
        pr.log(
            f"{step}: a new session, for another model, effort or set of tools; it starts with no history"
        )
        s["id"] = None  # so sandbox.record counts this step's cost from the new session alone
    agent, environment = await kit.agent_for(client, agent_spec(s), step.split(":")[0])
    made = await client.beta.sessions.create(
        agent=agent, environment_id=environment, budget=kit.budget(room), title=f"pr-crew {step}"
    )
    kit.SESSIONS[made.id] = kit.new_state(pr, s["model"], s.get("effort"), tuple(s["tools"]))
    return made.id, kit.SESSIONS[made.id]  # s["id"] is set from the result, as on the Agent SDK


async def first_inputs(pr, step, s, st, message):
    """What goes out first: results the session still owes (a held answer, or calls left at a cap),
    then the step's message with the budget line and its answer's fields. In a closing turn the hooks
    refuse each waiting call, saying to answer now, and no message is sent."""
    note = kit.budget_note(st, 0.0, s["grant"], s["schema"])
    parts = [message] if isinstance(message, str) else message
    text = [
        {"type": "text", "text": sandbox.inert(p if isinstance(p, str) else p["text"])}
        for p in parts
    ]
    held, waiting, st["held"], st["waiting"] = st["held"], st["waiting"], [], []
    if waiting and step.endswith(":last"):
        refused = [await call_result(pr, step, s, c) for c in waiting]
        refused[-1]["content"][-1]["text"] += "\n\n" + note
        return [refused]
    owed = held or [(c["id"], "Not run: the limit for that step was reached.") for c in waiting]
    message = [{"type": "user.message", "content": [*text, {"type": "text", "text": note}]}]
    todo = (
        [[result(i, said) for i, said in owed]] if owed else []
    )  # owed results take one short turn
    return todo + [message]


def result(call_id, text, bad=False):
    return {
        "type": "user.custom_tool_result",
        "custom_tool_use_id": call_id,
        "is_error": bad,
        "content": [{"type": "text", "text": text or "(no output)"}],
    }


# (c) The event loop: every tool call through the step's hooks, whatever order the events come in
async def one_session(pr, step, message, s):
    """The step on one session, to a valid answer (held until the session is resumed) or a cap."""
    client, stream, st, before = AsyncAnthropic(max_retries=4, timeout=60), None, None, s.get("id")
    try:
        sid, st = await open_session(client, pr, step, s)
        todo, t, fresh = await first_inputs(pr, step, s, st, message), kit.Count(), sid != before
        # Results the session owes take a short turn before the step's message.
        step_message, acking = todo[-1], len(todo) > 1
        calls, asked, stop, answer, busy = {}, [], "", None, ""
        mine = parked = False
        nudges = goes = 0

        async def send(events=None, retry=True):  # the next of todo goes when events is None
            sender = client if retry else client.with_options(max_retries=0)
            await sender.beta.sessions.events.send(sid, events=events or todo[0])
            if events is None:
                todo.pop(0)  # taken off only once it is sent

        # events() sends the first input, and looks whether a failed send had landed before it retries.
        stream = kit.events(client, sid, st["seen"], lambda: send(retry=False), lambda: todo.pop(0))
        while True:
            e = await kit.next_event(stream, kit.WAKE if parked else None)
            if e is None and parked and busy and (wait := kit.backoff(pr, goes, 0.0)) is not None:
                # The public events reference: after an exhausted turn, send a new prompt.
                goes, parked = goes + 1, False
                await asyncio.sleep(wait)
                if todo:  # the step's message had not gone yet
                    acking = False
                    await send()
                else:  # "go on", or the step's message again when none of its requests ran
                    await send(kit.go_on() if t.turns > t.acks else step_message)
                continue
            if e is None:
                break
            # Idle events count only after what we sent has arrived.
            mine = mine or e.type in ("user.message", "user.custom_tool_result")
            parked = parked and e.type != "session.status_running"  # it went on by itself
            if e.type == "agent.custom_tool_use":
                calls[e.id] = {"id": e.id, "name": e.name, "input": e.input or {}}
            elif e.type == "span.model_request_end" and e.model_usage and not e.is_error:
                reached = count(s, st, t, e.model_usage.model_dump(), acking)  # every request
                stop, busy = stop or reached, ""
                yield kit.AssistantMessage(e.model_usage.model_dump())
            elif e.type == "session.status_idle" and mine:
                why = e.stop_reason.type
                if why == "requires_action":  # the calls it waits on; some may not have arrived yet
                    ids = e.stop_reason.event_ids
                    asked += [i for i in ids if i not in asked and i not in t.done]
                elif why == "end_turn" and acking:  # the short turn is over: now the step's message
                    acking = False
                    await send()
                elif why == "end_turn" and not stop and (nudges := nudges + 1) <= NUDGES:
                    await send(kit.user_text(kit.NUDGE))
                elif why == "retries_exhausted" and busy and fresh and not t.turns:
                    raise kit.Busy(busy)  # its first request never ran: nothing is lost
                elif why == "retries_exhausted" and not stop:
                    parked = True  # the service may try again by itself: wait a little
                else:
                    stop = stop or ("" if why == "end_turn" else f"error_{why}")
                    break
            elif e.type == "session.error":
                pr.log(f"{step}: the session said {sandbox.shown(str(e.error), 300)}")
                stop = stop or kit.stop_of(e.error)  # a full context stops the step
                busy = kit.busy(e.error) or busy  # overloaded or rate limited, no longer retrying
            elif e.type in ("session.status_terminated", "session.deleted"):
                if busy and fresh and not t.turns:
                    raise kit.Busy(busy)
                stop, st["broken"] = "error_during_execution", True
                break
            if asked and all(i in calls for i in asked):  # every call the idle named is here
                batch, asked = [calls.pop(i) for i in asked], []
                stop, answer, results = await take_turn(pr, step, s, st, t, batch, acking, stop)
                if answer is not None or stop:
                    break
                await send(results)
        if parked:  # it did not go on: end its turn, so that no request runs uncounted
            stop = stop or "error_retries_exhausted"
            await send([{"type": "user.interrupt"}])
        ended = stop or "success"
        yield kit.ResultMessage(sid, t.usage, t.turns, st["usd"], bool(stop), ended, answer)
    except kit.Busy:  # deleted now if it can be; else close() deletes it at the end
        st["broken"] = True
        await kit.drop(client, sid)
        raise
    # Not GeneratorExit: meter() closes this generator after the result.
    except (Exception, asyncio.CancelledError):
        if st is not None:  # calls may be left with no result: it is not resumed
            st["broken"] = True
        raise
    finally:
        if stream is not None:
            await kit.close_stream(stream)
        await client.close()


# (c) A busy service: a new session whose first request is refused starts again, after a wait
async def query_managed(pr, step, message, s):
    """The Agent SDK's query() on Claude Managed Agents: yields each model request's usage, then the
    step's result. When the service refuses a new session's first request as overloaded or rate
    limited, nothing was done: that session is deleted and a new one tried after a growing wait."""
    waited = 0.0
    for attempt in range(1000):
        try:
            async for m in one_session(pr, step, message, s):
                yield m
            return
        except kit.Busy as busy:
            if (
                wait := kit.backoff(pr, attempt, waited)
            ) is None:  # ten minutes, or the crew's clock
                raise sandbox.Stopped(f"{step}: the service stayed busy ({busy})") from None
            pr.log(f"{step}: the service was busy ({busy}); a new session in {wait:.0f} s")
            await asyncio.sleep(wait)
            waited += wait


# (c) continued: a turn's calls get acknowledged, held as the answer, or run through the hooks
async def take_turn(pr, step, s, st, t, batch, acking, stop):
    """(stop, answer, results) for one turn's calls. A valid answer stands even at a cap; a cap or too
    many wrong answers leave the calls waiting; else the results to send, with the budget line."""
    t.done.update(c["id"] for c in batch)
    results, answer = await answer_calls(pr, step, s, st, batch, acking, bool(stop))
    t.tries += 0 if acking else sum(c["name"] == kit.ANSWER for c in batch)
    if answer is not None:
        return "", answer, []
    stop = stop or ("error_no_acknowledgement" if acking and t.acks >= ACK_MOST else "")
    stop = stop or ("error_no_valid_answer" if t.tries >= ANSWER_TRIES else "")
    if stop:
        st["waiting"] = batch  # answered when the session is resumed
        return stop, None, []
    if not acking:  # the budget line after the turn's last result
        results[-1]["content"][-1]["text"] += "\n\n" + kit.budget_note(st, t.usd, s["grant"])
    return "", None, results


async def answer_calls(pr, step, s, st, batch, acking, capped):
    """(results, answer): acknowledgements in the short turn; a valid answer, held; else, below a cap,
    each call run through the hooks, and a wrong answer told what is wrong."""
    if acking:  # the model is only acknowledging: nothing runs
        return [result(c["id"], ACK) for c in batch], None
    for c in batch:
        value = kit.fit(c["input"], s["schema"])  # the other shapes' fields dropped
        if c["name"] == kit.ANSWER and not kit.problems(value, s["schema"]):
            st["held"] = [(d["id"], ACK if d is c else BESIDE) for d in batch]  # sent when resumed
            return [], value
    if capped:
        return [], None
    return [await call_result(pr, step, s, c) for c in batch], None


async def call_result(pr, step, s, call):
    """A wrong answer is told what is wrong; any other call runs through the hooks."""
    if call["name"] == kit.ANSWER:
        faults = kit.problems(kit.fit(call["input"], s["schema"]), s["schema"])
        return result(
            call["id"],
            "Not recorded: " + "; ".join(faults[:10] or ["it came after the limit"]),
            True,
        )
    return result(call["id"], *await run_tool(pr, step, s, call))


# (c) One tool call: the step's own hooks decide, the tool runs here, in the jail
async def run_tool(pr, step, s, call):
    """(text, is_error) for one call, as the Agent SDK's CLI gives it: the PreToolUse hook decides (and
    rewrites a command into the jail, in every permission mode on this runtime), the tool runs here, the
    PostToolUse hook shapes the output."""
    name, given, cwd = kit.INSIDE.get(call["name"]), dict(call["input"]), str(s["cwd"])
    if name not in s["tools"]:
        return f"{call['name']} is not a tool of this session", True
    if faults := kit.input_faults(name, given):  # the hook and the tool must see the same input
        return "InputValidationError: " + "; ".join(faults), True
    hooks, note = s.get("hooks") or {}, ""
    if not hooks.get("PreToolUse"):  # a session with tools and no guard runs none of them
        return "Not run: this session has no guard() hook", True
    try:
        for m in [m for m in hooks.get("PreToolUse", []) if re.fullmatch(m.matcher, name)]:
            said = (
                await m.hooks[0](
                    {"tool_name": name, "tool_input": given, "cwd": cwd}, call["id"], None
                )
                or {}
            )
            said = said.get("hookSpecificOutput", {})
            note = said.get("additionalContext") or note  # the warning near a limit
            if said.get("permissionDecision") == "deny":
                return "\n\n".join(
                    filter(None, [note, said.get("permissionDecisionReason", "refused")])
                ), True
            given = said.get("updatedInput", given)
    except Exception as error:  # noqa: BLE001 - on_failure="block"
        return f"blocked: the check failed ({type(error).__name__})", True
    try:
        text, bad = await asyncio.to_thread(
            kit.run_one, pr, name, given, Path(cwd), step, s.get("settings")
        )
        after = "PostToolUse"
    except sandbox.Stopped:  # a jail did not end: no later call reads a copy it may still write
        raise
    except Exception as error:  # noqa: BLE001 - an odd input fails this call, not the run
        text, bad = (
            sandbox.inert(
                f"{call['name']} failed: {type(error).__name__}: {sandbox.shown(str(error))}"
            ),
            True,
        )
        after = "PostToolUseFailure" if hooks.get("PostToolUseFailure") else "PostToolUse"
    for m in [
        m for m in hooks.get(after, []) if re.fullmatch(m.matcher, name)
    ]:  # one of them, every call
        done = {
            "tool_name": name,
            "tool_input": given,
            "tool_response": text,
            "error": text if bad else "",
        }
        said = await m.hooks[0](done, call["id"], None) or {}
        text = said.get("hookSpecificOutput", {}).get("updatedToolOutput", text)
    if name == "Bash" and not await sandbox.own_thread(sandbox.left_jails_ended, pr, s):
        raise sandbox.Stopped(f"a command's jail did not end after it, so {step} stops")
    return "\n\n".join(filter(None, [note, text])), bad


# (d) Cost and caps, counted here from each request, as the Agent SDK's CLI counts them
def count(s, st, t, usage, acking):
    """Adds one request to the step's and the session's dollars; the cap it reached, or "". The short
    turns that take owed results count in dollars, not against the turn limit."""
    paid = sandbox.list_price(s["model"], usage)
    t.turns, t.acks, t.usd, st["usd"] = t.turns + 1, t.acks + acking, t.usd + paid, st["usd"] + paid
    for k, v in usage.items():
        t.usage[k] = t.usage.get(k, 0) + (v if isinstance(v, int) else 0)
    if t.turns - t.acks >= s["turns"]:
        return "error_max_turns"  # pipeline.ask() then gives the session one closing turn
    return "error_max_budget_usd" if t.usd >= s["grant"] else ""


# (e) Clean up: this run's sessions go (they hold the pull request), then what it made
def close(pr):
    """The run's sessions deleted and what it made archived. repo.finish calls it once, however the
    run ended (report.within_minutes ends with repo.finish too)."""
    mine = [sid for sid, st in kit.SESSIONS.items() if st["pr"] == id(pr)]
    kit.close(pr, mine)
    for sid in mine:
        kit.SESSIONS.pop(sid, None)
