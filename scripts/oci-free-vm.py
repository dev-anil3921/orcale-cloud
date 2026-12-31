"""One OCI launch; GitHub workflow state is a durable fail-closed circuit breaker.

No automatic replay after an ambiguous launch. Never run outside GitHub Actions.
"""
import datetime as dt
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import urllib.request
import urllib.error


class Stop(Exception):
    pass


def response_data(raw, operation, allow_empty_list=False):
    # OCI CLI 3.99.1 cli_util.render suppresses output for an empty list.
    # Caller permits this ONLY after rc=0 from unfiltered instance list --all.
    if allow_empty_list and not raw.strip():
        return []
    try:
        payload = json.loads(raw)
    except (ValueError, TypeError):
        raise Stop(f"{operation}: response was empty or invalid JSON; no raw response logged.") from None
    if not isinstance(payload, dict) or "data" not in payload:
        raise Stop(f"{operation}: response missing expected data field.")
    data = payload["data"]
    if allow_empty_list and (not isinstance(data, list) or any(not isinstance(item, dict) for item in data)):
        raise Stop(f"{operation}: expected a list of instance records.")
    return data


def diagnostic(error):
    # Exception text may contain keys, URLs or API payloads. Only fixed categories.
    if isinstance(error, FileNotFoundError):
        return "required executable or file was not found"
    if isinstance(error, subprocess.TimeoutExpired):
        return "command timed out"
    if isinstance(error, KeyError):
        return "response or configuration is missing an expected field"
    if isinstance(error, (TypeError, AttributeError)):
        return "response has an unexpected structure"
    if isinstance(error, ValueError):
        return "invalid value or response format"
    if isinstance(error, OSError):
        return "network or local I/O failure"
    return "unexpected internal failure"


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


def launch_once(oci, set_enabled, args):
    # Acknowledged durable disable BEFORE the request. Failure/cancellation leaves
    # subsequent scheduled runs disabled, even if OCI accepted the request.
    set_enabled(False)
    result = oci(*args, check=False)
    if result.returncode:
        category = rejection(result.stderr)
        if category in ("capacity", "rate-limit"):
            set_enabled(True)
            print(f"OCI {category}; no retry inside this run. A future trigger may try again; no script cooldown.")
            return
        raise Stop("Launch outcome needs inspection. Workflow remains disabled; do not blindly re-enable.")
    try:
        instance = json.loads(result.stdout)["data"]
        if not isinstance(instance.get("id"), str) or not instance["id"].startswith("ocid1.instance."):
            raise ValueError()
    except (ValueError, KeyError, TypeError, AttributeError):
        raise Stop("Unusable launch response. Workflow remains disabled; inspect Oracle first.") from None
    print("Oracle accepted the instance creation. Workflow disabled. Check instance state and IP in Oracle; running/SSH readiness is not yet verified.")


def main(phase="provision"):
    if os.environ.get("GITHUB_ACTIONS") != "true":
        raise Stop("Run only through the guarded GitHub workflow.")
    env = os.environ
    required = ["GH_TOKEN", "GITHUB_REPOSITORY", "GITHUB_RUN_ID"]
    if phase == "provision":
        required += ["OCI_USER_OCID",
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
        operation = "GitHub workflow " + ("read" if method == "GET" else "state update")
        print(f"Checking {operation}.", flush=True)
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                body = response.read()
                return json.loads(body) if body else None
        except urllib.error.HTTPError as error:
            raise Stop(f"{operation} failed with HTTP {int(error.code)}. Check Actions permissions and repository policy.") from None
        except urllib.error.URLError:
            raise Stop(f"{operation} failed: network connection error.") from None
        except (ValueError, TypeError):
            raise Stop(f"{operation} failed: invalid JSON response.") from None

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
        raise Stop("Do not re-run provisioning jobs. Use a new workflow dispatch instead.")
    if not deadline(env.get("OCI_RETRY_UNTIL", ""), dt.datetime.now(dt.timezone.utc)):
        enabled(False)
        raise Stop("OCI_RETRY_UNTIL is missing, expired, invalid or over seven days away. Workflow disabled.")
    if env.get("OCI_FREE_TIER_CONFIRMED") != "true":
        raise Stop("Set OCI_FREE_TIER_CONFIRMED only after checking the tenancy-wide free allowance and no competing provisioning.")
    if phase == "gate":
        with open(env["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
            output.write("ready=true\n")
        print("Configuration valid. OCI request phase may proceed.")
        return
    # Direct execution is not a route around the gate: only the workflow sets
    # this value from this run's successful preflight output.
    if env.get("OCI_GATE_READY") != "true":
        raise Stop("OCI request phase requires this run's successful configuration gate.")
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
        print("Validating SSH public-key format.", flush=True)
        if subprocess.run(["ssh-keygen", "-l", "-f", str(ssh)], capture_output=True).returncode:
            raise Stop("Invalid SSH public key.")

        def oci(*args, check=True):
            labels = {
                ("iam", "region-subscription", "list"): "OCI home-region lookup",
                ("compute", "instance", "list"): "OCI instance inventory",
                ("network", "subnet", "get"): "OCI subnet lookup",
                ("compute", "image", "get"): "OCI image lookup",
                ("compute", "instance", "launch"): "OCI launch request",
            }
            operation = labels.get(tuple(args[:3]), "OCI command")
            print(f"Starting {operation}.", flush=True)
            result = subprocess.run(["oci", "--config-file", str(config), "--no-retry",
                                     "--connection-timeout", "15", "--read-timeout", "60",
                                     *args, "--output", "json"], capture_output=True, text=True, timeout=90)
            if check:
                if result.returncode:
                    # Rate limits and lookup failures must not be treated as empty inventory.
                    category = rejection(result.stderr)
                    raise Stop(f"{operation} failed ({category}); no launch. Raw API output withheld.")
                return response_data(
                    result.stdout, operation,
                    allow_empty_list=tuple(args[:3]) == ("compute", "instance", "list") and "--all" in args,
                )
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
        main("gate" if sys.argv[1:] == ["--gate"] else "provision")
    except Stop as error:
        print(str(error))
        raise SystemExit(1) from None
    except Exception as error:
        # Never print raw OCI/HTTP errors, config, OCIDs, IPs or credentials.
        print(f"Operation failed: {diagnostic(error)}. See the last operation label above. Inspect workflow state and Oracle before re-enabling.")
        raise SystemExit(1) from None
