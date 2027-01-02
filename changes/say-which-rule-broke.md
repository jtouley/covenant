- A build is refused where dbt builds a table under another name than covenant asks for, and says so. That happens without
  `macros/generate_schema_name.sql` where `covenant.yaml` names a schema. No rule could be asked of such a table again: with
  `tests_per: table` one broken rule was told as all of them not running, and a table that is not served passed unmeasured.
