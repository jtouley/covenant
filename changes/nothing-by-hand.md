- `covenant check` refuses code written by hand that nobody approved: dbt's files in every folder that `dbt_project.yml` names, local
  and listed packages, hooks, the macros under `rules:`, the functions under `transforms:`, and SQL text in the packages that the
  new setting `answering:` names. `handwritten: allow` no longer lets code pass. A repository that has such code runs
  `covenant check --accept-new` once, which writes `by-hand.yaml`, and gives that file an owner in `CODEOWNERS`
  ([#173](https://github.com/jtouley/covenant/issues/173)).
