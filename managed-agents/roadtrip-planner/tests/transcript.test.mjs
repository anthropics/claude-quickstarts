import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";
import ts from "typescript";

// Use the existing TypeScript dependency so these tests also run on Node 20.
const source = await readFile(new URL("../src/lib/transcript.ts", import.meta.url), "utf8");
const { outputText } = ts.transpileModule(source, {
  compilerOptions: { module: ts.ModuleKind.ESNext, target: ts.ScriptTarget.ES2022 },
});
const { foldTranscript } = await import(
  "data:text/javascript;base64," + Buffer.from(outputText).toString("base64")
);

const event = (type, id, fields = {}) => ({
  type,
  id,
  processed_at: "2026-12-23T00:00:00Z",
  ...fields,
});
const user = () =>
  event("user.message", "user-1", { content: [{ type: "text", text: "Plan a trip" }] });
const tool = () =>
  event("agent.tool_use", "tool-1", {
    name: "bash",
    input: { command: "echo planning" },
    evaluated_permission: "allow",
  });
const model = () => event("span.model_request_start", "model-1");
const thread = () =>
  event("session.thread_created", "thread-event-1", {
    session_thread_id: "sthr-reviewer",
    agent_name: "Plan reviewer",
    workflow_run_id: null,
  });
const preview = () =>
  event("agent.message", "preview-1", {
    content: [{ type: "text", text: "Unfinished draft" }],
  });
const pending = () => [user(), tool(), model(), thread()];

for (const terminal of ["session.status_terminated", "session.deleted"]) {
  test(terminal + " settles in-flight work without requiring an idle event", () => {
    const [turn] = foldTranscript([...pending(), event(terminal, "terminal-1")]);

    assert.equal(turn.rail.length, 3);
    assert.ok(turn.rail.every((item) => !item.live));
    const call = turn.parts.find((part) => part.kind === "tool").call;
    assert.equal(call.state, "error");
    assert.notEqual(call.output, "");
  });

  test(terminal + " discards speculative text and thinking previews", () => {
    const [turn] = foldTranscript(
      [user(), event(terminal, "terminal-1")],
      preview(),
      "thinking-preview-1",
    );

    assert.deepEqual(turn.parts, []);
    assert.deepEqual(turn.rail, []);
  });

  test(terminal + " preserves completed content, results, and usage", () => {
    const completed = [
      user(),
      model(),
      event("span.model_request_end", "model-end-1", {
        model_request_start_id: "model-1",
        is_error: false,
        model_usage: {
          input_tokens: 11,
          output_tokens: 7,
          cache_read_input_tokens: 3,
          cache_creation_input_tokens: 2,
        },
      }),
      tool(),
      event("agent.tool_result", "result-1", {
        tool_use_id: "tool-1",
        is_error: false,
        content: [{ type: "text", text: "completed output" }],
      }),
      event("agent.message", "answer-1", {
        content: [{ type: "text", text: "Saved answer" }],
      }),
    ];

    assert.deepEqual(
      foldTranscript([...completed, event(terminal, "terminal-1")]),
      foldTranscript(completed),
    );
  });
}

test("idle still settles interrupted work", () => {
  const [turn] = foldTranscript([
    ...pending(),
    event("session.status_idle", "idle-1", {
      stop_reason: { type: "end_turn" },
      stop_details: null,
    }),
  ]);

  assert.ok(turn.rail.every((item) => !item.live));
  assert.equal(turn.parts[0].call.state, "error");
  assert.equal(turn.parts[0].call.output, "interrupted");
});

test("running and rescheduled sessions retain live work and previews", () => {
  const [turn] = foldTranscript(
    [...pending(), event("session.status_rescheduled", "retry-1")],
    preview(),
    "thinking-preview-1",
  );

  assert.ok(turn.rail.every((item) => item.live));
  assert.equal(turn.parts[0].call.state, "running");
  assert.equal(turn.parts.at(-1).streaming, true);
});

test("a terminated child thread does not terminate primary work or previews", () => {
  const [turn] = foldTranscript(
    [
      ...pending(),
      event("session.thread_status_terminated", "thread-end-1", {
        session_thread_id: "sthr-reviewer",
        agent_name: "Plan reviewer",
      }),
    ],
    preview(),
  );

  assert.equal(turn.rail.find((item) => item.kind === "thread").live, false);
  assert.ok(turn.rail.filter((item) => item.kind !== "thread").every((item) => item.live));
  assert.equal(turn.parts.at(-1).streaming, true);
});

test("a buffered message still replaces its matching preview", () => {
  const buffered = { ...preview(), processed_at: "2026-12-23T00:00:01Z" };
  const [turn] = foldTranscript([user(), buffered], preview());

  assert.equal(turn.parts.length, 1);
  assert.equal(turn.parts[0].streaming, false);
});
