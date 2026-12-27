"""账号、对话、任务与成果的业务表。触发器和回收站视图由 Alembic 管理。"""

import sqlalchemy as sa
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


from .dispatch import DispatchColumns, dispatch_constraints


class AgentBase(DeclarativeBase):
    type_annotation_map = {str: sa.Text()}


class WorkingMemory(AgentBase):
    __tablename__ = "working_memories"

    user_id: Mapped[str] = mapped_column(sa.ForeignKey("users.user_id", ondelete="CASCADE"), primary_key=True)
    session_id: Mapped[str] = mapped_column(sa.ForeignKey("sessions.session_id", ondelete="CASCADE"), primary_key=True)
    context_epoch: Mapped[int] = mapped_column(primary_key=True)
    scope_hash: Mapped[str] = mapped_column(primary_key=True)
    deck_id: Mapped[str] = mapped_column(primary_key=True)
    source_run_id: Mapped[str] = mapped_column(sa.ForeignKey("runs.run_id", ondelete="CASCADE"))
    plan_id: Mapped[str] = mapped_column(sa.ForeignKey("artifacts.artifact_id", ondelete="CASCADE"))
    goal_json: Mapped[str]
    version: Mapped[int]
    updated_at: Mapped[str]

    __table_args__ = (sa.CheckConstraint("context_epoch>0 AND version>0"),)


class AgentDispatch(DispatchColumns, AgentBase):
    __tablename__ = "task_outbox"
    __table_args__ = dispatch_constraints("('qa','agent','switch_summary')")


class ModelCall(AgentBase):
    """付费请求意图与结果引用，一次调用仅属于一轮问答或一次切换。"""
    __tablename__ = "model_calls"

    call_id: Mapped[str] = mapped_column(primary_key=True)
    run_id: Mapped[str | None] = mapped_column(sa.ForeignKey("runs.run_id"))
    switch_id: Mapped[str | None] = mapped_column(sa.ForeignKey("model_switches.switch_id"))
    step_key: Mapped[str]
    attempt_no: Mapped[int]
    dispatch_id: Mapped[str]
    model_config_revision: Mapped[int]
    provider_request_id: Mapped[str | None]
    state: Mapped[str]
    started_at: Mapped[str]
    settled_at: Mapped[str | None]
    result_ref: Mapped[str | None]
    error_code: Mapped[str | None]

    __table_args__ = (
        sa.CheckConstraint("attempt_no>0"),
        sa.CheckConstraint("(run_id IS NULL)<>(switch_id IS NULL)"),
        sa.CheckConstraint("state IN ('intent','succeeded','failed','unknown')"),
        sa.CheckConstraint("state<>'succeeded' OR result_ref IS NOT NULL"),
        sa.UniqueConstraint("run_id", "step_key", "attempt_no"),
        sa.UniqueConstraint("switch_id", "step_key", "attempt_no"),
        sa.Index("calls_dispatch", "dispatch_id", "state"),
    )


class User(AgentBase):
    __tablename__ = "users"

    user_id: Mapped[str] = mapped_column(primary_key=True)
    username: Mapped[str]
    username_key: Mapped[str] = mapped_column(sa.Computed("lower(username)", persisted=True))
    display_name: Mapped[str]
    password_hash: Mapped[str]
    role: Mapped[str] = mapped_column(server_default=sa.text("'user'"))
    status: Mapped[str] = mapped_column(server_default=sa.text("'active'"))
    created_at: Mapped[str]
    updated_at: Mapped[str]

    quota_bytes: Mapped[int] = mapped_column(server_default=sa.text("2147483648"))
    storage_pending: Mapped[str | None]

    __table_args__ = (
        sa.CheckConstraint("quota_bytes>0"),
        sa.UniqueConstraint("username_key"),
        sa.CheckConstraint("length(username) BETWEEN 3 AND 24 AND username NOT GLOB '*[^A-Za-z0-9_]*'"),
        sa.CheckConstraint("length(trim(display_name)) BETWEEN 1 AND 32"),
        sa.CheckConstraint("length(password_hash) > 0"),
        sa.CheckConstraint("role IN ('user','admin')"),
        sa.CheckConstraint("status IN ('active','disabled')"),
    )


class AuthSession(AgentBase):
    __tablename__ = "auth_sessions"

    auth_session_id: Mapped[str] = mapped_column(primary_key=True)
    user_id: Mapped[str]
    token_hash: Mapped[str]
    remember_token_hash: Mapped[str | None]
    previous_remember_hash: Mapped[str | None]
    created_at: Mapped[str]
    last_seen_at: Mapped[str]
    expires_at: Mapped[str]
    remember_expires_at: Mapped[str | None]
    revoked_at: Mapped[str | None]

    __table_args__ = (
        sa.ForeignKeyConstraint(["user_id"], ["users.user_id"]),
        sa.Index("auth_previous", "previous_remember_hash", sqlite_where=sa.text("previous_remember_hash IS NOT NULL")),
        sa.Index("auth_by_user", "user_id"),
        sa.UniqueConstraint("remember_token_hash"),
        sa.UniqueConstraint("token_hash"),
        sa.CheckConstraint("(remember_token_hash IS NULL) = (remember_expires_at IS NULL)"),
    )


class UserModelConfig(AgentBase):
    __tablename__ = "user_model_configs"

    config_id: Mapped[str] = mapped_column(primary_key=True)
    user_id: Mapped[str]
    config_name: Mapped[str]
    base_url: Mapped[str]
    model_name: Mapped[str]
    api_key_ciphertext: Mapped[bytes]
    key_version: Mapped[int]
    is_default: Mapped[int]
    revision: Mapped[int] = mapped_column(server_default=sa.text("1"))
    last_test_at: Mapped[str | None]
    last_test_result: Mapped[str | None]
    created_at: Mapped[str]
    updated_at: Mapped[str]

    __table_args__ = (
        sa.ForeignKeyConstraint(["user_id"], ["users.user_id"]),
        sa.Index("one_default_model_per_user", "user_id", unique=True, sqlite_where=sa.text("is_default=1")),
        sa.UniqueConstraint("user_id", "config_name"),
        sa.CheckConstraint("length(trim(config_name)) BETWEEN 1 AND 40"),
        sa.CheckConstraint("key_version > 0"),
        sa.CheckConstraint("is_default IN (0,1)"),
        sa.CheckConstraint("revision > 0"),
        sa.CheckConstraint("(last_test_at IS NULL) = (last_test_result IS NULL)"),
    )


class ChatSession(AgentBase):
    __tablename__ = "sessions"

    session_id: Mapped[str] = mapped_column(primary_key=True)
    user_id: Mapped[str]
    paper_id: Mapped[str | None]
    source_deleted_at: Mapped[str | None]
    title: Mapped[str]
    custom_title: Mapped[int] = mapped_column(server_default=sa.text("0"))
    model_config_id: Mapped[str | None]
    model_config_revision: Mapped[int | None]
    model_binding_hash: Mapped[str | None]
    context_epoch: Mapped[int] = mapped_column(server_default=sa.text("1"))
    context_summary: Mapped[str] = mapped_column(server_default=sa.text("''"))
    summary_through_turn: Mapped[int] = mapped_column(server_default=sa.text("0"))
    created_at: Mapped[str]
    updated_at: Mapped[str]
    scope_mode: Mapped[str] = mapped_column(server_default=sa.text("'selected'"))
    selected_paper_ids_json: Mapped[str] = mapped_column(server_default=sa.text("'[]'"))
    focus_paper_id: Mapped[str | None]
    scope_revision: Mapped[int] = mapped_column(server_default=sa.text("1"))
    summary_sources_json: Mapped[str | None]
    imports_json: Mapped[str] = mapped_column(server_default=sa.text("'[]'"))
    revisions_json: Mapped[str] = mapped_column(server_default=sa.text("'{}'"))
    focus_task_id: Mapped[str | None]
    focus_revision: Mapped[int] = mapped_column(server_default=sa.text("0"))

    __table_args__ = (
        sa.CheckConstraint("scope_mode IN ('auto','selected','library')"),
        sa.CheckConstraint("scope_revision>0"),
        sa.CheckConstraint("focus_revision>=0"),
        sa.CheckConstraint("json_type(selected_paper_ids_json)='array'"),
        sa.ForeignKeyConstraint(["user_id"], ["users.user_id"]),
        sa.Index("session_owner", "session_id", "user_id", unique=True),
        sa.Index("sessions_paper", "user_id", "paper_id"),
        sa.Index("sessions_recent", "user_id", sa.desc("updated_at"), "session_id"),
        sa.CheckConstraint("custom_title IN (0,1)"),
        sa.CheckConstraint("context_epoch>0"),
        sa.CheckConstraint("(model_config_id IS NULL) = (model_config_revision IS NULL)"),
        sa.CheckConstraint("(model_config_id IS NULL) = (model_binding_hash IS NULL)"),
    )


class ConversationTask(AgentBase):
    """同一会话内跨次执行的目标，实际状态由最后一次关联的 Run 提供。"""
    __tablename__ = "conversation_tasks"

    task_id: Mapped[str] = mapped_column(primary_key=True)
    session_id: Mapped[str]
    user_id: Mapped[str]
    context_epoch: Mapped[int]
    kind: Mapped[str]
    goal: Mapped[str]
    created_at: Mapped[str]

    __table_args__ = (
        sa.ForeignKeyConstraint(["session_id", "user_id"], ["sessions.session_id", "sessions.user_id"], ondelete="CASCADE"),
        sa.CheckConstraint("context_epoch>0"),
        sa.CheckConstraint("kind IN ('question','presentation')"),
        sa.Index("conversation_tasks_session", "session_id", "context_epoch"),
    )


class Run(AgentBase):
    __tablename__ = "runs"

    run_id: Mapped[str] = mapped_column(primary_key=True)
    session_id: Mapped[str]
    request_id: Mapped[str]
    turn_index: Mapped[int]
    question: Mapped[str]
    mode: Mapped[str]
    model_config_id: Mapped[str]
    model_config_revision: Mapped[int]
    model_name_snapshot: Mapped[str]
    context_epoch: Mapped[int]
    status: Mapped[str]
    stage: Mapped[str]
    error_code: Mapped[str | None]
    error: Mapped[str | None]
    result_json: Mapped[str] = mapped_column(server_default=sa.text("'{}'"))
    retry_of: Mapped[str | None]
    created_at: Mapped[str]
    started_at: Mapped[str | None]
    finished_at: Mapped[str | None]
    wait_for_batch: Mapped[int] = mapped_column(server_default=sa.text("0"))
    ingestion_id: Mapped[str | None]
    scope_snapshot_json: Mapped[str | None]
    source_state_json: Mapped[str | None]
    checkpoint_json: Mapped[str | None]
    cancel_requested_at: Mapped[str | None]
    presentation_spec_json: Mapped[str | None]
    conversation_task_id: Mapped[str | None] = mapped_column(sa.ForeignKey("conversation_tasks.task_id"))
    continued_from_run_id: Mapped[str | None] = mapped_column(sa.ForeignKey("runs.run_id"))
    route_action: Mapped[str | None]
    route_source: Mapped[str | None]
    route_snapshot_json: Mapped[str | None]
    decision_json: Mapped[str | None]

    __table_args__ = (
        sa.ForeignKeyConstraint(["retry_of", "session_id", "context_epoch"], ["runs.run_id", "runs.session_id", "runs.context_epoch"]),
        sa.ForeignKeyConstraint(["session_id"], ["sessions.session_id"]),
        sa.CheckConstraint("wait_for_batch IN (0,1) AND (wait_for_batch=0 OR status='queued')"),
        sa.Index("one_active_run", "session_id", unique=True,
                 sqlite_where=sa.text("status IN ('running','retry_wait','recovering','cancel_requested',"
                                      "'needs_confirmation') OR (status='queued' AND wait_for_batch=0)")),
        sa.Index("batch_waiters", "session_id", "turn_index", sqlite_where=sa.text("wait_for_batch=1")),
        sa.Index("runs_conversation_task", "conversation_task_id", "turn_index"),
        sa.CheckConstraint("route_action IN ('start','resume','render','retry')"),
        sa.CheckConstraint("route_source IN ('rule','model')"),
        sa.CheckConstraint("route_snapshot_json IS NULL OR json_type(route_snapshot_json)='object'"),
        sa.CheckConstraint("decision_json IS NULL OR json_type(decision_json)='object'"),
        sa.UniqueConstraint("run_id", "session_id", "context_epoch"),
        sa.UniqueConstraint("run_id", "session_id"),
        sa.UniqueConstraint("session_id", "turn_index"),
        sa.UniqueConstraint("session_id", "request_id"),
        sa.CheckConstraint("turn_index>0"),
        sa.CheckConstraint("mode IN ('qa','agent')"),
        sa.CheckConstraint("status IN ('queued','running','completed','failed','interrupted','retry_wait',"
                           "'recovering','cancel_requested','cancelled','needs_confirmation')"),
        sa.CheckConstraint("presentation_spec_json IS NULL OR json_type(presentation_spec_json)='object'"),
        sa.CheckConstraint("checkpoint_json IS NULL OR json_type(checkpoint_json)='object'"),
    )


class Message(AgentBase):
    __tablename__ = "messages"

    message_id: Mapped[str] = mapped_column(primary_key=True)
    session_id: Mapped[str]
    run_id: Mapped[str]
    sequence_index: Mapped[int]
    scope: Mapped[str]
    parent_call_id: Mapped[str | None]
    native_id: Mapped[str]
    role: Mapped[str]
    message_json: Mapped[str]
    visible: Mapped[int] = mapped_column(server_default=sa.text("0"))
    created_at: Mapped[str]

    __table_args__ = (
        sa.ForeignKeyConstraint(["run_id", "session_id"], ["runs.run_id", "runs.session_id"]),
        sa.Index("one_visible_role", "run_id", "role", unique=True, sqlite_where=sa.text("visible=1")),
        sa.UniqueConstraint("run_id", "scope", "native_id"),
        sa.UniqueConstraint("run_id", "sequence_index"),
        sa.CheckConstraint("role IN ('human','ai','tool')"),
        sa.CheckConstraint("visible IN (0,1)"),
    )


class RunPlan(AgentBase):
    """执行计划按版本追加，演示稿修订号与此无关。"""
    __tablename__ = "run_plans"
    run_id: Mapped[str] = mapped_column(sa.ForeignKey("runs.run_id", ondelete="CASCADE"), primary_key=True)
    version: Mapped[int] = mapped_column(primary_key=True)
    goal: Mapped[str]
    delivery: Mapped[str]
    source: Mapped[str]
    reason: Mapped[str | None]
    created_at: Mapped[str]
    __table_args__ = (sa.CheckConstraint("version BETWEEN 1 AND 4"),)


class RunStage(AgentBase):
    """阶段依次执行，结果只登记定位信息。"""
    __tablename__ = "run_stages"
    run_id: Mapped[str] = mapped_column(primary_key=True)
    version: Mapped[int] = mapped_column(primary_key=True)
    stage_id: Mapped[str] = mapped_column(primary_key=True)
    position: Mapped[int]
    goal: Mapped[str]
    depends_on: Mapped[str | None]
    check_name: Mapped[str]
    status: Mapped[str]
    result_ref: Mapped[str | None]
    gap: Mapped[str | None]
    __table_args__ = (
        sa.ForeignKeyConstraint(["run_id","version"],["run_plans.run_id","run_plans.version"],ondelete="CASCADE"),
        sa.UniqueConstraint("run_id","version","position"),
        sa.CheckConstraint("status IN ('pending','running','passed','blocked','failed','superseded')"),
    )


class RunEvent(AgentBase):
    __tablename__ = "run_events"

    run_id: Mapped[str] = mapped_column(primary_key=True)
    seq: Mapped[int] = mapped_column(primary_key=True)
    event_type: Mapped[str]
    payload_json: Mapped[str]
    created_at: Mapped[str]

    __table_args__ = (
        sa.ForeignKeyConstraint(["run_id"], ["runs.run_id"]),
        sa.CheckConstraint("seq>0"),
    )


class Artifact(AgentBase):
    __tablename__ = "artifacts"

    artifact_id: Mapped[str] = mapped_column(primary_key=True)
    user_id: Mapped[str]
    session_id: Mapped[str | None]
    run_id: Mapped[str | None]
    paper_id: Mapped[str | None]
    context_epoch: Mapped[int]
    kind: Mapped[str]
    filename: Mapped[str]
    media_type: Mapped[str]
    size_bytes: Mapped[int]
    sha256: Mapped[str]
    deck_id: Mapped[str | None]
    revision: Mapped[int]
    source_artifact_id: Mapped[str | None]
    status: Mapped[str] = mapped_column(server_default=sa.text("'available'"))
    created_at: Mapped[str]
    ingestion_id: Mapped[str | None]
    sources_json: Mapped[str | None]

    dependencies_json: Mapped[str | None]
    layout: Mapped[int] = mapped_column(server_default=sa.text("1"))
    expires_at: Mapped[str | None]

    output_key: Mapped[str | None]

    __table_args__ = (
        sa.Index("artifact_output", "run_id", "output_key", unique=True,
                 sqlite_where=sa.text("output_key IS NOT NULL")),
        sa.CheckConstraint("layout IN (1,2)"),
        sa.ForeignKeyConstraint(["run_id", "session_id", "context_epoch"], ["runs.run_id", "runs.session_id", "runs.context_epoch"]),
        sa.ForeignKeyConstraint(["session_id", "user_id"], ["sessions.session_id", "sessions.user_id"]),
        sa.ForeignKeyConstraint(["user_id"], ["users.user_id"]),
        sa.Index("artifact_expiry", "expires_at", sqlite_where=sa.text("expires_at IS NOT NULL")),
        sa.Index("deck_version", "user_id", "deck_id", "revision", unique=True, sqlite_where=sa.text("kind='plan'")),
        sa.Index("artifacts_by_run", "run_id"),
        sa.Index("artifacts_by_session", "session_id", "context_epoch", sa.desc("created_at")),
        sa.Index("artifacts_by_owner", "user_id", sa.desc("created_at")),
        sa.CheckConstraint("context_epoch>0"),
        sa.CheckConstraint("size_bytes>0"),
        sa.CheckConstraint("revision>0"),
        sa.CheckConstraint("status IN ('available','trashed')"),
        sa.CheckConstraint("(session_id IS NULL) = (run_id IS NULL)"),
    )


class ModelSwitch(AgentBase):
    __tablename__ = "model_switches"

    switch_id: Mapped[str] = mapped_column(primary_key=True)
    session_id: Mapped[str]
    request_id: Mapped[str]
    source_epoch: Mapped[int]
    source_config_id: Mapped[str]
    source_revision: Mapped[int]
    source_label: Mapped[str]
    target_config_id: Mapped[str]
    target_revision: Mapped[int]
    target_label: Mapped[str]
    through_turn: Mapped[int]
    last_turn: Mapped[int]
    status: Mapped[str]
    summary: Mapped[str] = mapped_column(server_default=sa.text("''"))
    authorized_artifacts: Mapped[str] = mapped_column(server_default=sa.text("'[]'"))
    error_code: Mapped[str | None]
    created_at: Mapped[str]
    expires_at: Mapped[str]
    confirmed_at: Mapped[str | None]
    ingestion_id: Mapped[str | None]
    sources_json: Mapped[str | None]

    __table_args__ = (
        sa.ForeignKeyConstraint(["session_id"], ["sessions.session_id"]),
        sa.Index("one_confirmed_switch", "session_id", "source_epoch", unique=True, sqlite_where=sa.text("status='confirmed'")),
        sa.Index("one_pending_switch", "session_id", unique=True, sqlite_where=sa.text("status IN ('generating','ready')")),
        sa.UniqueConstraint("session_id", "request_id"),
        sa.CheckConstraint("status IN ('generating','ready','confirmed','cancelled','failed','expired','unknown')"),
    )


class DeletionBatch(AgentBase):
    __tablename__ = "deletion_batches"

    deletion_id: Mapped[str] = mapped_column(primary_key=True)
    user_id: Mapped[str]
    request_id: Mapped[str]
    target_type: Mapped[str]
    target_id: Mapped[str]
    request_hash: Mapped[str]
    preview_version: Mapped[str]
    kept_json: Mapped[str]
    created_at: Mapped[str]

    __table_args__ = (
        sa.ForeignKeyConstraint(["user_id"], ["users.user_id"]),
        sa.UniqueConstraint("deletion_id", "user_id"),
        sa.UniqueConstraint("user_id", "request_id"),
    )


class TrashItem(AgentBase):
    __tablename__ = "trash_items"

    trash_id: Mapped[str] = mapped_column(primary_key=True)
    deletion_id: Mapped[str]
    user_id: Mapped[str]
    resource_type: Mapped[str]
    resource_id: Mapped[str]
    display_json: Mapped[str]
    trashed_at: Mapped[str]
    purge_after: Mapped[str]
    status: Mapped[str]
    action_id: Mapped[str | None]
    error: Mapped[str | None]
    updated_at: Mapped[str]

    __table_args__ = (
        sa.ForeignKeyConstraint(["deletion_id", "user_id"], ["deletion_batches.deletion_id", "deletion_batches.user_id"]),
        sa.Index("trash_owner", "user_id", sa.desc("trashed_at")),
        sa.Index("trash_actions", "user_id", "action_id"),
        sa.Index("trash_expiry", "status", "purge_after"),
        sa.Index("one_open_item", "user_id", "resource_type", "resource_id", unique=True, sqlite_where=sa.text("status IN ('trashed','restoring','purging')")),
        sa.UniqueConstraint("deletion_id", "resource_type", "resource_id"),
        sa.CheckConstraint("resource_type IN ('paper','session','artifact')"),
        sa.CheckConstraint("status IN ('trashed','restoring','restored','purging','purged')"),
    )
