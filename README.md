# Revailo Cloud Software Engineer Take-Home

- [ASSIGNMENT.md](ASSIGNMENT.md) — prompt and requirements
- [REPORT.md](REPORT.md) — Part 1 investigation, root causes, before/after results, ruled-out checks, customer note, and cloud scaling analysis
- [takeoff-pipeline/](takeoff-pipeline/) — fixed local pipeline reproduction and regression suite (`pytest`)
- [cloud/](cloud/) — Part 2 Terraform stack (`Step Functions` Standard `Map` -> `Lambda` -> `DynamoDB`), smoke script, unit test, and [cloud/CLOUD-PROOF.md](cloud/CLOUD-PROOF.md)

## Quick Verification

```bash
# Part 1 suite
cd takeoff-pipeline && python -m pytest -v

# Part 2 Terraform & Lambda unit check
cd cloud
terraform fmt -check
terraform init -backend=false && terraform validate
python -m pytest test_lambda.py -v
```
