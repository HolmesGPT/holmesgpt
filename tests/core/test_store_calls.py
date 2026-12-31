import re
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from postgrest.exceptions import APIError as PGAPIError

from holmes.core.supabase_dal import SupabaseDal
from holmes.core.table_store import TableStore

SOURCE_ROOT = Path(__file__).parent.parent.parent / "holmes"
DAL_FILE = SOURCE_ROOT / "core" / "supabase_dal.py"
TABLE_FALLBACK_FILE = SOURCE_ROOT / "core" / "table_store.py"
TABLE_CALL = re.compile(r"\.(?:table|from_|from_table)\(")
STORE_FUNCTION = re.compile(r"holmes_\w+_v1")
USER_ID = "00000000-0000-0000-0000-000000000002"
RUN_ID = "00000000-0000-0000-0000-000000000003"

STORE_CALLS = [
    ("holmes_issue_v1", lambda dal: dal.get_issue_data(RUN_ID)),
    ("holmes_runbooks_v1", lambda dal: dal.get_skill_catalog()),
    ("holmes_runbooks_v1", lambda dal: dal.get_skill_content(RUN_ID)),
    ("holmes_runbooks_v1", lambda dal: dal.get_personal_skill_catalog(USER_ID)),
    ("holmes_runbooks_v1", lambda dal: dal.get_personal_skill_content(RUN_ID, USER_ID)),
    ("holmes_runbooks_v1", lambda dal: dal.get_resource_instructions("alert", "name")),
    ("holmes_runbooks_v1", lambda dal: dal.get_global_instructions_for_account()),
    ("holmes_account_settings_v1", lambda dal: dal.get_conversation_executor_sizes()),
    ("holmes_account_settings_v1", lambda dal: dal.get_skill_hierarchy_config()),
    ("holmes_status_metadata_v1", lambda dal: dal.get_holmes_status_metadata("c")),
    ("holmes_has_scheduled_prompts_v1", lambda dal: dal.has_scheduled_prompt_definitions()),
    ("holmes_oauth_tokens_v1", lambda dal: dal.get_oauth_token("p", USER_ID, "h")),
    ("holmes_oauth_tokens_v1", lambda dal: dal.get_all_oauth_tokens_for_cluster("h")),
    ("holmes_upsert_oauth_token_v1", lambda dal: dal.upsert_oauth_token("p", "t", "h", user_id=USER_ID)),
    ("holmes_delete_oauth_token_v1", lambda dal: dal.delete_oauth_token("p", USER_ID, "h")),
    ("holmes_upsert_status_v1", lambda dal: dal.upsert_holmes_status({"cluster_id": "c"})),
    ("holmes_sync_toolsets_v1", lambda dal: dal.sync_toolsets([{"toolset_name": "t"}], "c")),
    ("holmes_sync_skills_v1", lambda dal: dal.sync_skills([{"skill_name": "s"}], "c", prune=True)),
    ("holmes_record_usage_v1", lambda dal: dal.record_usage_event(MagicMock())),
    ("holmes_update_run_status_v1", lambda dal: dal.update_run_status(RUN_ID, MagicMock(value="running"))),
    ("holmes_create_session_token_v1", lambda dal: dal.create_session_token()),
]


@pytest.fixture
def dal():
    with patch("holmes.core.supabase_dal.create_client"):
        dal = SupabaseDal(cluster="test-cluster")
    dal.enabled = True
    dal.account_id = "00000000-0000-0000-0000-000000000001"
    dal.user_id = USER_ID
    dal._store_functions_missing = False
    dal.client = MagicMock()
    dal.client.rpc.return_value.execute.return_value.data = None
    query = dal.client.table.return_value
    for method in ("select", "eq", "filter", "in_", "limit", "upsert", "delete", "update", "insert"):
        getattr(query, method).return_value = query
    query.not_ = query
    query.execute.return_value = MagicMock(data=[], count=0)
    return dal


def function_not_found():
    return PGAPIError({"code": "PGRST202", "message": "Could not find the function"})


def test_store_is_called_through_functions_only():
    table_calls = [
        source_file.relative_to(SOURCE_ROOT).as_posix()
        for source_file in sorted(SOURCE_ROOT.rglob("*.py"))
        if source_file != TABLE_FALLBACK_FILE
        and TABLE_CALL.search(source_file.read_text())
    ]
    assert table_calls == []


def test_every_store_function_has_a_table_fallback():
    store_functions = set(STORE_FUNCTION.findall(DAL_FILE.read_text()))
    assert store_functions == {function for function, _ in STORE_CALLS}
    assert all(callable(getattr(TableStore, function, None)) for function in store_functions)


@pytest.mark.parametrize("function, call", STORE_CALLS)
def test_calls_the_store_function_and_no_table(dal, function, call):
    call(dal)
    assert [rpc_call.args[0] for rpc_call in dal.client.rpc.call_args_list] == [function]
    dal.client.table.assert_not_called()


@pytest.mark.parametrize("function, call", STORE_CALLS)
def test_uses_tables_when_the_function_is_missing(dal, function, call):
    dal.client.rpc.side_effect = function_not_found()
    call(dal)
    call(dal)
    assert dal.client.rpc.call_count == 1
    assert dal.client.table.called


def test_other_errors_do_not_fall_back_to_tables(dal):
    dal.client.rpc.side_effect = PGAPIError({"code": "42501", "message": "refused"})
    with pytest.raises(PGAPIError):
        dal.create_session_token()
    dal.client.table.assert_not_called()
