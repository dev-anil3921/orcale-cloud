"""One OCI launch; GitHub workflow state is a durable fail-closed circuit breaker.

No automatic replay after an ambiguous launch. Never run outside GitHub Actions.
"""
import datetime as dt
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import urllib.request


class Stop(Exception):
    pass


def rejection(raw):
    """Only structured, recognized rejections allow another scheduled attempt."""
    for offset, char in enumerate(raw):
        if char != "{":
            continue
        try:
            value, _ = json.JSONDecoder().raw_decode(raw[offset:])
        except ValueError:
            continue
        if not isinstance(value, dict):
            continue
        status, code = value.get("status"), value.get("code")
        message = str(value.get("message", "")).lower()
        if status == 429 and code == "TooManyRequests":
            return "rate-limit"
        if status == 500 and code == "InternalError" and (
            "out of host capacity" in message or "out of capacity for shape" in message
        ):
            return "capacity"
    return "uncertain-or-rejected"


def deadline(value, now):
    try:
        until = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
        if until.tzinfo is None:
            raise ValueError()
        return now < until <= now + dt.timedelta(days=7)
    except (ValueError, TypeError):
        return False


def cooled_down(runs, current_id, now):
    """Include failed/cancelled runs: neither proves no remote request occurred."""
    for run in runs:
        if str(run["id"]) == str(current_id):
            continue
        started = dt.datetime.fromisoformat(run["created_at"].replace("Z", "+00:00"))
        if started.tzinfo is None:
            raise Stop("Invalid workflow history timestamp.")
        if now - started < dt.timedelta(hours=6):
            return False
    return True


def launch_once(oci, set_enabled, args):
    # Acknowledged durable disable BEFORE the request. Failure/cancellation leaves
    # subsequent scheduled runs disabled, even if OCI accepted the request.
    set_enabled(False)
    result = oci(*args, check=False)
    if result.returncode:
        category = rejection(result.stderr)
        if category in ("capacity", "rate-limit"):
            set_enabled(True)
            print(f"OCI {category}; no immediate retry. No further launch for at least six hours; schedule timing may vary.")
            return
        raise Stop("Launch outcome needs inspection. Workflow remains disabled; do not blindly re-enable.")
    try:
        instance = json.loads(result.stdout)["data"]
        if not isinstance(instance.get("id"), str) or not instance["id"].startswith("ocid1.instance."):
            raise ValueError()
    except (ValueError, KeyError, TypeError, AttributeError):
        raise Stop("Unusable launch response. Workflow remains disabled; inspect Oracle first.") from None
    print("Oracle accepted the instance creation. Workflow disabled. Check instance state and IP in Oracle; running/SSH readiness is not yet verified.")


def main():
    if os.environ.get("GITHUB_ACTIONS") != "true":
        raise Stop("Run only through the guarded GitHub workflow.")
    env = os.environ
    required = ["GH_TOKEN", "GITHUB_REPOSITORY", "GITHUB_RUN_ID", "OCI_USER_OCID",
                "OCI_TENANCY_OCID", "OCI_FINGERPRINT", "OCI_REGION", "OCI_PRIVATE_KEY",
                "OCI_COMPARTMENT_ID", "OCI_SUBNET_ID", "OCI_AVAILABILITY_DOMAIN",
                "OCI_IMAGE_ID", "OCI_SSH_PUBLIC_KEY"]
    if any(not env.get(key, "").strip() for key in required):
        raise Stop("Missing required configuration. No OCI launch.")
    repo = env["GITHUB_REPOSITORY"]
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo):
        raise Stop("Invalid repository.")

    def github(path, method="GET"):
        request = urllib.request.Request(
            f"https://api.github.com/repos/{repo}/{path}", method=method,
            headers={"Authorization": f"Bearer {env['GH_TOKEN']}",
                     "Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"},
            data=b"" if method == "PUT" else None)
        with urllib.request.urlopen(request, timeout=30) as response:
            body = response.read()
            return json.loads(body) if body else None

    run = github(f"actions/runs/{int(env['GITHUB_RUN_ID'])}")
    workflow_path = f"actions/workflows/{int(run['workflow_id'])}"

    def enabled(value):
        github(workflow_path + ("/enable" if value else "/disable"), "PUT")
        expected = "active" if value else "disabled_manually"
        if github(workflow_path)["state"] != expected:
            raise Stop("Workflow state update not confirmed. Stop; inspect workflow state.")

    if github(workflow_path)["state"] != "active":
        print("Workflow disabled; queued run will not launch.")
        return
    if int(env.get("GITHUB_RUN_ATTEMPT", "1")) != 1:
        raise Stop("Do not re-run provisioning jobs. Use a new run only after cooldown and Oracle inspection.")
    history = github(workflow_path + "/runs?per_page=100")["workflow_runs"]
    if not cooled_down(history, env["GITHUB_RUN_ID"], dt.datetime.now(dt.timezone.utc)):
        print("Six-hour cooldown since the previous workflow run has not elapsed. No OCI requests.")
        return
    if not deadline(env.get("OCI_RETRY_UNTIL", ""), dt.datetime.now(dt.timezone.utc)):
        enabled(False)
        raise Stop("Retry deadline expired/invalid or over seven days away. Workflow disabled.")
    if env.get("OCI_FREE_TIER_CONFIRMED") != "true":
        raise Stop("Owner must confirm tenancy-wide free allowance, platform image and no competing provisioning first.")
    # Reject malformed config instead of silently stripping arbitrary characters.
    for key in ["OCI_USER_OCID", "OCI_TENANCY_OCID", "OCI_COMPARTMENT_ID", "OCI_SUBNET_ID", "OCI_IMAGE_ID"]:
        if not re.fullmatch(r"ocid1\.[A-Za-z0-9._-]+", env[key]):
            raise Stop("Invalid OCI identifier.")
    if not re.fullmatch(r"[a-z0-9-]+", env["OCI_REGION"]) or not re.fullmatch(r"[a-fA-F0-9:]+", env["OCI_FINGERPRINT"]):
        raise Stop("Invalid OCI region or fingerprint.")
    public_key = env["OCI_SSH_PUBLIC_KEY"].strip()
    if len(public_key.splitlines()) != 1:
        raise Stop("Supply exactly one SSH public key.")
    with tempfile.TemporaryDirectory(prefix="po-oci-") as directory:
        root = Path(directory)
        private = root / "api-key.pem"
        private.write_text(env["OCI_PRIVATE_KEY"].replace("\r", ""))
        private.chmod(0o600)
        config = root / "config"
        config.write_text("[DEFAULT]\n" + "\n".join([
            f"user={env['OCI_USER_OCID']}", f"tenancy={env['OCI_TENANCY_OCID']}",
            f"fingerprint={env['OCI_FINGERPRINT']}", f"region={env['OCI_REGION']}", f"key_file={private}"]))
        config.chmod(0o600)
        ssh = root / "ssh.pub"
        ssh.write_text(public_key + "\n")
        if subprocess.run(["ssh-keygen", "-l", "-f", str(ssh)], capture_output=True).returncode:
            raise Stop("Invalid SSH public key.")

        def oci(*args, check=True):
            result = subprocess.run(["oci", "--config-file", str(config), "--no-retry",
                                     "--connection-timeout", "15", "--read-timeout", "60",
                                     *args, "--output", "json"], capture_output=True, text=True, timeout=90)
            if check:
                if result.returncode:
                    # Rate limits and lookup failures must not be treated as empty inventory.
                    raise Stop("OCI preflight failed; no launch. Wait for next scheduled check.")
                return json.loads(result.stdout)["data"]
            return result

        regions = oci("iam", "region-subscription", "list", "--all")
        if not any(r["is-home-region"] and r["region-name"] == env["OCI_REGION"] for r in regions):
            raise Stop("Selected region is not the tenancy home region.")
        instances = oci("compute", "instance", "list", "--compartment-id", env["OCI_COMPARTMENT_ID"], "--all")
        existing = [i for i in instances if i["lifecycle-state"] != "TERMINATED" and
                    (i.get("display-name") in ("po-watchdog-pilot", "free-arm-vm") or i.get("shape") == "VM.Standard.A1.Flex")]
        if existing:
            enabled(False)
            print("Existing target/A1 instance found (including transitional states). Workflow disabled; inspect Oracle.")
            return
        subnet = oci("network", "subnet", "get", "--subnet-id", env["OCI_SUBNET_ID"])
        if subnet.get("prohibit-public-ip-on-vnic") or subnet.get("lifecycle-state") != "AVAILABLE":
            raise Stop("Subnet unavailable or prohibits public IPs.")
        ad = env["OCI_AVAILABILITY_DOMAIN"]
        if subnet.get("availability-domain") not in (None, ad):
            raise Stop("Subnet and availability domain do not match.")
        image = oci("compute", "image", "get", "--image-id", env["OCI_IMAGE_ID"])
        if image.get("operating-system") != "Canonical Ubuntu" or image.get("operating-system-version") != "24.04" or "aarch64" not in image.get("display-name", "").lower() or image.get("lifecycle-state") != "AVAILABLE":
            raise Stop("Choose the reviewed Ubuntu 24.04 aarch64 platform image.")
        if image.get("compartment-id") is not None:
            raise Stop("Custom images are not permitted by this free-platform-image workflow.")
        launch_once(oci, enabled, ["compute", "instance", "launch",
            "--compartment-id", env["OCI_COMPARTMENT_ID"], "--availability-domain", ad,
            "--shape", "VM.Standard.A1.Flex", "--shape-config", '{"ocpus":2,"memoryInGBs":12}',
            "--image-id", env["OCI_IMAGE_ID"], "--boot-volume-size-in-gbs", "50",
            "--subnet-id", env["OCI_SUBNET_ID"], "--assign-public-ip", "true",
            "--is-pv-encryption-in-transit-enabled", "true",
            "--instance-options", '{"areLegacyImdsEndpointsDisabled":true}',
            "--display-name", "po-watchdog-pilot", "--ssh-authorized-keys-file", str(ssh)])


if __name__ == "__main__":
    try:
        main()
    except Stop as error:
        print(str(error))
        raise SystemExit(1) from None
    except Exception:
        # Never print raw OCI/HTTP errors, config, OCIDs, IPs or credentials.
        print("Operation failed. No automatic immediate retry. Inspect workflow state and Oracle before re-enabling.")
        raise SystemExit(1) from None
