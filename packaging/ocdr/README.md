# ocdr · OpenCDR CLI

Install and manage OpenCDR Core and Fleet Manager on AWS. Use Python 3.11 or
newer in a dedicated environment. On macOS, Linux or WSL, run

```bash
python3 -m venv "$HOME/.ocdr-cli"
. "$HOME/.ocdr-cli/bin/activate"
python -m pip install --upgrade ocdr
ocdr --version
ocdr install
```

- Run `ocdr install core` to monitor one AWS account or join a Fleet.
- Run `ocdr install fleet` to start a multi-account deployment.
- Run `ocdr list` to see your local installation records.
- Run `ocdr upgrade` to [review a deployment upgrade](https://github.com/opencdr-io/ocdr/blob/main/docs/core-upgrades.md). Updating the CLI itself leaves existing AWS stacks unchanged.

For standalone alert setup, select Core **v1.4.0** in the source release
picker. Fleet Manager **v0.2.0** supports registration and collection.
Centralized notification setup requires a newer Fleet release. Check the
[compatibility guide](https://opencdr.io/docs/reference/compatibility/) before
choosing components.

Installing the CLI does not require AWS credentials or a Serverless license.
Deploying services requires AWS access. Without an official signing key in
the CLI, choose a reviewed source release or an approved catalogue. Building
from source may require Serverless, Docker and Python 3.12.

**Upgrading from opencdr-deploy or a historical Core wheel?** Use a fresh
Python environment to avoid overlapping files. Keep your saved configuration.
This package includes the `ocdr` and `opencdr-deploy` commands and the
`opencdr_deploy` Python module.

See the [installation guide](https://github.com/opencdr-io/ocdr/blob/main/docs/manual-installation.md)
for AWS access, installation scopes and artifact verification.
