-- 会话与它的附属内容。对话过程保存在 AgentWeft 的任务事件中，这里只保存框架没有的内容。
-- 可以重复执行。
CREATE SCHEMA IF NOT EXISTS harnessix;

CREATE TABLE IF NOT EXISTS harnessix.threads (
    thread_id      uuid PRIMARY KEY,
    workspace      text NOT NULL,
    forked_from    uuid,
    created_at     timestamptz NOT NULL DEFAULT clock_timestamp(),
    archived_at    timestamptz,
    archive_reason text
);

-- 会话中的一轮对话。分叉出的会话复制来源会话的行，因此同一轮可以属于多个会话。
CREATE TABLE IF NOT EXISTS harnessix.turns (
    thread_id    uuid NOT NULL REFERENCES harnessix.threads ON DELETE CASCADE,
    position     integer NOT NULL,
    turn_id      uuid NOT NULL,
    -- 执行这一轮的任务；受理之前为空。
    run_id       uuid,
    -- 本轮第 n 个事件的游标是 first_cursor + n。
    first_cursor bigint NOT NULL,
    request_id   text NOT NULL,
    retry_of     uuid,
    prompt       text NOT NULL,
    limits       jsonb NOT NULL,
    created_at   timestamptz NOT NULL DEFAULT clock_timestamp(),
    -- 模型已经给出最后的回复，不再接受追加的说明。
    sealed       boolean NOT NULL DEFAULT false,
    -- 执行时的上下文已经清理，不能再从这一轮分叉。
    context_dropped boolean NOT NULL DEFAULT false,
    PRIMARY KEY (thread_id, position),
    UNIQUE (thread_id, turn_id)
);

-- 用户在执行过程中追加的说明。
CREATE TABLE IF NOT EXISTS harnessix.notes (
    note_id  uuid PRIMARY KEY,
    turn_id  uuid NOT NULL,
    position bigint GENERATED ALWAYS AS IDENTITY,
    text     text NOT NULL
);
CREATE INDEX IF NOT EXISTS notes_of_turn ON harnessix.notes (turn_id, position);

-- 已经开始执行的、有副作用的工具调用。
CREATE TABLE IF NOT EXISTS harnessix.calls (
    call_id uuid PRIMARY KEY,
    turn_id uuid NOT NULL
);

-- 对文件的修改，供撤销使用。内容为空表示文件不存在。
CREATE TABLE IF NOT EXISTS harnessix.edits (
    call_id  uuid PRIMARY KEY,
    turn_id  uuid NOT NULL,
    position bigint GENERATED ALWAYS AS IDENTITY,
    path     text NOT NULL,
    before   text,
    after    text
);

-- 供用户审批时查看的差异。
CREATE TABLE IF NOT EXISTS harnessix.artifacts (
    thread_id   uuid NOT NULL REFERENCES harnessix.threads ON DELETE CASCADE,
    artifact_id uuid NOT NULL,
    reference   jsonb NOT NULL,
    content     text NOT NULL,
    PRIMARY KEY (thread_id, artifact_id)
);

-- 每次启动使用的配置，只追加，最后一行是当前配置。
CREATE TABLE IF NOT EXISTS harnessix.activations (
    position      bigint PRIMARY KEY GENERATED ALWAYS AS IDENTITY,
    activated_at  timestamptz NOT NULL DEFAULT clock_timestamp(),
    config_sha256 text NOT NULL,
    profile_id    text NOT NULL,
    action_sha256 text NOT NULL
);

-- 每一轮的执行情况。框架没有列出任务的接口，因此直接读取它的表。
CREATE OR REPLACE VIEW harnessix.turn_views AS
SELECT t.*, r.state, r.error, r.finished_at, coalesce(r.last_seq, 0) AS last_seq,
       r.cancel_requested_at IS NOT NULL AS cancelling,
       latest.status, coalesce(latest.created_at, t.created_at) AS updated_at,
       coalesce(spent.steps, 0) AS steps,
       coalesce(spent.input_tokens, 0) AS input_tokens,
       coalesce(spent.output_tokens, 0) AS output_tokens
  FROM harnessix.turns t
  LEFT JOIN agentweft.runs r ON r.tenant_id = 'local' AND r.run_id = t.run_id
  LEFT JOIN LATERAL (
       SELECT e.payload #>> '{data,status}' AS status, e.created_at
         FROM agentweft.run_events e
        WHERE e.tenant_id = 'local' AND e.run_id = t.run_id
          AND e.payload #>> '{data,type}' = 'turn_state_changed'
        ORDER BY e.seq DESC LIMIT 1) latest ON true
  LEFT JOIN LATERAL (
       SELECT max((e.payload #>> '{data,step}')::integer) AS steps,
              sum((e.payload #>> '{data,usage,inputTokens}')::bigint)::bigint AS input_tokens,
              sum((e.payload #>> '{data,usage,outputTokens}')::bigint)::bigint AS output_tokens
         FROM agentweft.run_events e
        WHERE e.tenant_id = 'local' AND e.run_id = t.run_id
          AND e.payload #>> '{data,type}' = 'usage_updated') spent ON true;
