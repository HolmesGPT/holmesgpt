from datetime import datetime
from typing import TYPE_CHECKING, Any, Dict, List, Optional
from uuid import uuid4

from postgrest.types import ReturnMethod

if TYPE_CHECKING:
    from holmes.core.supabase_dal import SupabaseDal

ISSUES_TABLE = "Issues"
GROUPED_ISSUES_TABLE = "GroupedIssues"
EVIDENCE_TABLE = "Evidence"
RUNBOOKS_TABLE = "HolmesRunbooks"
SESSION_TOKENS_TABLE = "AuthTokens"
HOLMES_STATUS_TABLE = "HolmesStatus"
HOLMES_TOOLSET = "HolmesToolsStatus"
HOLMES_CUSTOM_SKILLS_TABLE = "HolmesCustomSkills"
ACCOUNT_SETTINGS_TABLE = "AccountSettings"
SCHEDULED_PROMPTS_DEFINITIONS_TABLE = "ScheduledPromptsDefinitions"
SCHEDULED_PROMPTS_RUNS_TABLE = "ScheduledPromptsRuns"
OAUTH_TOKENS_TABLE = "OAuthTokens"
HOLMES_USAGE_EVENTS_TABLE = "HolmesUsageEvents"

ENRICHMENT_BLACKLIST = ["text_file", "graph", "ai_analysis", "holmes"]


class TableStore:
    """Table calls for a platform that does not have the store functions yet.

    Each method is named after the store function it stands in for and takes
    the same parameters.
    """

    def __init__(self, dal: "SupabaseDal"):
        self.dal = dal

    def _rows(self, table: str, columns: str, **filters: Any) -> List[Dict]:
        query = self.dal.client.table(table).select(columns).eq("account_id", self.dal.account_id)
        for column, value in filters.items():
            if value is not None:
                query = query.eq(column, value)
        return query.execute().data or []

    def _issue(self, table: str, issue_id: str) -> Optional[Dict]:
        rows = self.dal.client.table(table).select("*").filter("id", "eq", issue_id).execute().data
        return rows[0] if rows else None

    def holmes_issue_v1(self, _issue_id: str) -> Optional[Dict]:
        issue = self._issue(ISSUES_TABLE, _issue_id)
        if issue and issue["source"] == "prometheus":
            issue = self._issue(GROUPED_ISSUES_TABLE, _issue_id)
        if not issue:
            return None
        issue["evidence"] = (
            self.dal.client.table(EVIDENCE_TABLE)
            .select("*")
            .eq("issue_id", _issue_id)
            .not_.in_("enrichment_type", ENRICHMENT_BLACKLIST)
            .execute()
            .data
        )
        return issue

    def holmes_runbooks_v1(
        self,
        _subject_type: str,
        _subject_name: Optional[str],
        _runbook_id: Optional[str],
        _user_id: Optional[str],
        _enabled_only: bool,
    ) -> List[Dict]:
        return self._rows(
            RUNBOOKS_TABLE,
            "runbook_id, subject_name, symptoms, alerts, clusters, enabled, runbook",
            subject_type=_subject_type,
            subject_name=_subject_name,
            runbook_id=_runbook_id,
            user_id=_user_id,
            enabled=_enabled_only or None,
        )

    def holmes_account_settings_v1(self) -> Dict:
        rows = self._rows(ACCOUNT_SETTINGS_TABLE, "settings")
        return (rows[0].get("settings") or {}) if rows else {}

    def holmes_status_metadata_v1(self, _cluster: str) -> Any:
        rows = self._rows(HOLMES_STATUS_TABLE, "metadata", cluster_id=_cluster)
        return rows[0].get("metadata") if rows else None

    def holmes_has_scheduled_prompts_v1(self) -> bool:
        res = (
            self.dal.client.table(SCHEDULED_PROMPTS_DEFINITIONS_TABLE)
            .select("id", count="exact")  # type: ignore[arg-type]
            .eq("account_id", self.dal.account_id)
            .limit(1)
            .execute()
        )
        return bool(res.count)

    def holmes_oauth_tokens_v1(
        self,
        _signing_key_hash: Optional[str],
        _provider_name: Optional[str],
        _user_id: Optional[str],
        _cluster: Optional[str],
    ) -> List[Dict]:
        return self._rows(
            OAUTH_TOKENS_TABLE,
            "*",
            signing_key_hash=_signing_key_hash,
            provider_name=_provider_name,
            user_id=_user_id,
            origin_cluster_id=_cluster,
        )

    def holmes_upsert_oauth_token_v1(
        self,
        _cluster: str,
        _provider_name: str,
        _encrypted_token: str,
        _signing_key_hash: str,
        _token_expiry: Optional[str],
        _user_id: str,
    ) -> None:
        self.dal.client.table(OAUTH_TOKENS_TABLE).upsert(
            {
                "account_id": self.dal.account_id,
                "origin_cluster_id": _cluster,
                "provider_name": _provider_name,
                "encrypted_token": _encrypted_token,
                "signing_key_hash": _signing_key_hash,
                "token_expiry": _token_expiry,
                "updated_at": "now()",
                "user_id": _user_id,
            },
            on_conflict="account_id,provider_name,signing_key_hash,user_id",
        ).execute()

    def holmes_delete_oauth_token_v1(
        self, _provider_name: str, _user_id: str, _signing_key_hash: str
    ) -> None:
        self.dal.client.table(OAUTH_TOKENS_TABLE).delete().eq(
            "account_id", self.dal.account_id
        ).eq("provider_name", _provider_name).eq("user_id", _user_id).eq(
            "signing_key_hash", _signing_key_hash
        ).execute()

    def holmes_upsert_status_v1(self, _status: Dict) -> None:
        self.dal.client.table(HOLMES_STATUS_TABLE).upsert(
            {
                "account_id": self.dal.account_id,
                "updated_at": datetime.now().isoformat(),
                **_status,
            },
            on_conflict="account_id, cluster_id",
        ).execute()

    def _sync(
        self, table: str, name_column: str, cluster: str, rows: List[Dict], prune: bool
    ) -> None:
        if rows:
            self.dal.client.table(table).upsert(
                [{**row, "account_id": self.dal.account_id, "cluster_id": cluster} for row in rows],
                on_conflict=f"account_id, cluster_id, {name_column}",
            ).execute()
        if not prune:
            return
        stale = (
            self.dal.client.table(table)
            .delete()
            .eq("account_id", self.dal.account_id)
            .eq("cluster_id", cluster)
        )
        if rows:
            stale = stale.not_.in_(name_column, [row[name_column] for row in rows])
        stale.execute()

    def holmes_sync_toolsets_v1(self, _cluster: str, _toolsets: List[Dict]) -> None:
        self._sync(HOLMES_TOOLSET, "toolset_name", _cluster, _toolsets, True)

    def holmes_sync_skills_v1(
        self, _cluster: str, _skills: List[Dict], _prune: bool
    ) -> None:
        self._sync(HOLMES_CUSTOM_SKILLS_TABLE, "skill_name", _cluster, _skills, _prune)

    def holmes_record_usage_v1(self, _event: Dict) -> None:
        self.dal.client.table(HOLMES_USAGE_EVENTS_TABLE).insert(
            {"account_id": self.dal.account_id, **_event}
        ).execute()

    def holmes_update_run_status_v1(
        self, _run_id: str, _status: str, _msg: Optional[str]
    ) -> None:
        update_data = {"status": _status, "last_heartbeat_at": datetime.now().isoformat()}
        if _msg is not None:
            update_data["msg"] = _msg
        self.dal.client.table(SCHEDULED_PROMPTS_RUNS_TABLE).update(update_data).eq(
            "id", _run_id
        ).eq("account_id", self.dal.account_id).execute()

    def holmes_create_session_token_v1(self) -> str:
        token = str(uuid4())
        self.dal.client.table(SESSION_TOKENS_TABLE).insert(
            {
                "account_id": self.dal.account_id,
                "user_id": self.dal.user_id,
                "token": token,
                "type": "HOLMES",
            },
            returning=ReturnMethod.minimal,  # the user cannot read this table
        ).execute()
        return token
