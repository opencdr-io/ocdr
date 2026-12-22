# ocdr · OpenCDR CLI

Install and manage [OpenCDR Core and Fleet Manager](https://opencdr.io/docs/) on AWS. Use Python 3.11 or
newer in a dedicated environment. On macOS, Linux or WSL, run

```bash
python3 -m venv "$HOME/.ocdr-cli"
. "$HOME/.ocdr-cli/bin/activate"
python -m pip install --upgrade ocdr
ocdr --version
ocdr install
```

- Use `ocdr install core` for [one AWS account](https://opencdr.io/docs/start/one-account/).
- Use `ocdr install fleet` for [multiple accounts](https://opencdr.io/docs/start/multiple-accounts/).
- Use `ocdr install connect` to [connect a saved Fleet](https://opencdr.io/docs/fleet/connect/).
- Use `ocdr list` to see local installation records before [an upgrade](https://opencdr.io/docs/operate/upgrades/).

Installing the CLI does not require AWS credentials or a Serverless license.
Deploying services requires AWS access. Without an official signing key in
the CLI, choose a reviewed source release or an approved catalogue. Building
from source may require Serverless, Docker and Python 3.12.

**Upgrading from opencdr-deploy or a historical Core wheel?** Use a fresh
Python environment to avoid overlapping files. Keep your saved configuration.
This package includes the `ocdr` and `opencdr-deploy` commands and the
`opencdr_deploy` Python module.

Check [supported versions](https://opencdr.io/docs/reference/compatibility/) and
[what OpenCDR can access](https://opencdr.io/docs/security/access-and-data/) before
deployment. Check [MCP runtime availability](https://opencdr.io/docs/integrate/mcp/)
before adding an AI client. See the [manual installation guide](https://github.com/opencdr-io/ocdr/blob/main/docs/manual-installation.md)
for installation scopes and artifact verification.
