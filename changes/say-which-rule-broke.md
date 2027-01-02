- The rules of a table are asked where dbt built it. Without `macros/generate_schema_name.sql` dbt builds `main_<schema>`,
  and covenant looked in `<schema>`: nothing was measured, and with `tests_per: table` one broken rule was told as all of
  them not running. A build is now refused only where a table or one of its rules can't be asked even so, and says which.
