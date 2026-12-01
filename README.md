# LitLangLearn Story Library Pipeline

This MSIT 5910 capstone repository contains reviewed snapshots of the standalone Python story authoring pipeline.

- main represents the accepted local core from internal revision d97a0d1.
- develop/unit3 adds the provider integration, later cost guard and pilot evidence.

See [design](docs/design/architecture.md), [modules](docs/design/modules.md), and [requirements](docs/design/requirements.md). Code and tests are under src/slp_pipeline and tests. NGSL attribution and license are under resources/ngsl. The branches use new snapshot commits. The original working history remains separate.

The existing LitLangLearn app is a read-only dependency. Set SLP_TEST_APP_ROOT for app-context gate tests. Run the synthetic compatibility check with python verify_unit3.py --app-root PATH_TO_APP.

See the [pilot evidence](docs/evidence/pilot-summary.md).
