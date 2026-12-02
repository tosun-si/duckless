import duckdb
from duckless_runtime import RuntimeSettings, session_sql


def _settings() -> RuntimeSettings:
    return RuntimeSettings(
        memory_limit_gb=1,
        threads=1,
        temp_directory="/tmp/duckdb_tmp",
        temp_on_local_ssd=False,
        project_id=None,
        gcs_grpc=True,
    )


def test_session_settings_without_the_gcs_extension_are_accepted_by_duckdb():
    # Given the session statements that do not need the gcs extension
    statements = [s for s in session_sql(_settings()) if "gcs" not in s and "SECRET" not in s]
    con = duckdb.connect()

    # When the pinned DuckDB runs them
    for statement in statements:
        con.execute(statement)

    # Then gcs files land in the external file cache, which DuckDB 2.0 keeps for remote files only
    assert con.execute("SELECT current_setting('cache_local_files')").fetchall() == [(True,)]
    assert con.execute("SELECT current_setting('enable_external_file_cache')").fetchall() == [(True,)]
