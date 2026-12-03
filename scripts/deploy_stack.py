import sys, subprocess, uuid, os, json, time

template, stack_name, *parameter_pairs = sys.argv[1:]
region = os.environ.get("AWS_REGION", "ap-south-1")
parameters = []
for pair in parameter_pairs:
    key, value = pair.split("=", 1)
    parameters.append({"ParameterKey": key, "ParameterValue": value})
def aws(*args, check=True):
    return subprocess.run(["aws", *args, "--region", region], check=check, text=True, capture_output=True)
stack_info = aws(
    "cloudformation",
    "describe-stacks",
    "--stack-name", stack_name,
    "--query", "Stacks[0].StackStatus",
    "--output", "text",
    check=False
)

exists = stack_info.returncode == 0
print(f"DEBUG stack_name={stack_name}")
print(f"DEBUG describe_stacks_returncode={stack_info.returncode}")
print(f"DEBUG describe_stacks_stdout={stack_info.stdout.strip()}")
print(f"DEBUG describe_stacks_stderr={stack_info.stderr.strip()}")

if exists:
    status = stack_info.stdout.strip()

    # A REVIEW_IN_PROGRESS stack has not had its change set executed.
    # Delete the empty stack record so it can be created correctly.
    if status == "REVIEW_IN_PROGRESS":
        print(
            f"Stack {stack_name} is in REVIEW_IN_PROGRESS; "
            "deleting the unexecuted stack record before recreation..."
        )
        aws(
            "cloudformation", "delete-stack",
            "--stack-name", stack_name
        )
        aws(
            "cloudformation", "wait", "stack-delete-complete",
            "--stack-name", stack_name
        )
        exists = False

    elif status == "UPDATE_ROLLBACK_FAILED":
        print(
            f"Stack {stack_name} is in UPDATE_ROLLBACK_FAILED; "
            "continuing the rollback before updating..."
        )
        aws(
            "cloudformation", "continue-update-rollback",
            "--stack-name", stack_name
        )
        aws(
            "cloudformation", "wait", "stack-update-rollback-complete",
            "--stack-name", stack_name
        )

    elif status in ("ROLLBACK_FAILED", "ROLLBACK_COMPLETE"):
        print(
            f"Stack {stack_name} is in {status}; "
            "deleting it before recreation..."
        )
        aws(
            "cloudformation", "delete-stack",
            "--stack-name", stack_name
        )
        aws(
            "cloudformation", "wait", "stack-delete-complete",
            "--stack-name", stack_name
        )
        exists = False

    elif status == "DELETE_IN_PROGRESS":
        print(f"Stack {stack_name} is already being deleted; waiting...")
        aws(
            "cloudformation", "wait", "stack-delete-complete",
            "--stack-name", stack_name
        )
        exists = False

    elif status == "DELETE_COMPLETE":
        exists = False

kind = "UPDATE" if exists else "CREATE"
print(f"DEBUG change_set_type={kind}")

name = f"m2-{uuid.uuid4().hex[:12]}"

# CloudFormation TemplateBody limit is 51,200 bytes.
template_size = os.path.getsize(template)

print(f"DEBUG template={template}")
print(f"DEBUG template_size={template_size}")

template_args = []

if template_size <= 51200:
    # Small templates can be passed directly.
    template_args = [
        "--template-body",
        f"file://{template}"
    ]

else:
    # Large templates must be uploaded to S3.
    artifact_bucket = next(
        (
            p["ParameterValue"]
            for p in parameters
            if p["ParameterKey"] == "ArtifactBucket"
        ),
        None
    )

    if not artifact_bucket:
        raise SystemExit(
            "ERROR: Template exceeds 51,200 bytes, "
            "but ArtifactBucket parameter was not supplied."
        )

    template_key = (
        f"cloudformation/{stack_name}/"
        f"{uuid.uuid4().hex}-{os.path.basename(template)}"
    )

    print(
        f"Uploading large CloudFormation template to "
        f"s3://{artifact_bucket}/{template_key}"
    )

    aws(
        "s3",
        "cp",
        template,
        f"s3://{artifact_bucket}/{template_key}",
        "--sse",
        "AES256"
    )

    template_url = (
        f"https://{artifact_bucket}.s3."
        f"{region}.amazonaws.com/{template_key}"
    )

    print(f"DEBUG template_url={template_url}")

    template_args = [
        "--template-url",
        template_url
    ]

cmd = [
    "cloudformation",
    "create-change-set",
    "--stack-name", stack_name,
    *template_args,
    "--change-set-name", name,
    "--change-set-type", kind,
    "--capabilities", "CAPABILITY_NAMED_IAM",
    # Stack tags propagate to every taggable resource -> cost allocation tags for AWS Budgets / Cost Explorer.
    "--tags",
    "Key=Project,Value=MediSlot",
    f"Key=Environment,Value={next((p['ParameterValue'] for p in parameters if p['ParameterKey'] == 'Environment'), 'dev')}",
    "Key=ManagedBy,Value=CloudFormation",
    "--parameters"
] + [
    f"ParameterKey={p['ParameterKey']},ParameterValue={p['ParameterValue']}"
    for p in parameters
]

result = aws(*cmd, check=False)
if result.returncode:
    print(result.stderr)
    raise SystemExit(result.returncode)
for _ in range(90):
    info = aws("cloudformation", "describe-change-set", "--stack-name", stack_name,
               "--change-set-name", name, "--output", "json", check=False)
    if info.returncode == 0:
        data = json.loads(info.stdout)
        if data["Status"] in ("CREATE_COMPLETE", "FAILED"):
            break
    time.sleep(5)
else:
    raise SystemExit("Timed out waiting for Change Set creation")
print(json.dumps({"stack": stack_name, "type": kind, "status": data["Status"],
                  "reason": data.get("StatusReason"), "changes": [
                      {"action": c["ResourceChange"]["Action"],
                       "logicalId": c["ResourceChange"]["LogicalResourceId"],
                       "type": c["ResourceChange"]["ResourceType"]}
                      for c in data.get("Changes", [])]}, indent=2))
if data["Status"] != "CREATE_COMPLETE":
    reason = data.get("StatusReason", "")
    if "didn't contain changes" in reason or "No updates are to be performed" in reason:
        print("No changes to deploy.")
        raise SystemExit(0)
    raise SystemExit("Change Set failed; see reason above.")
aws("cloudformation", "execute-change-set", "--stack-name", stack_name, "--change-set-name", name)
waiter = "stack-create-complete" if kind == "CREATE" else "stack-update-complete"
try:
    aws("cloudformation", "wait", waiter, "--stack-name", stack_name)
except subprocess.CalledProcessError:
    print(f"\nERROR: Stack {stack_name} did not complete.")

    events = aws(
        "cloudformation",
        "describe-stack-events",
        "--stack-name", stack_name,
        "--output", "json",
        check=False
    )

    if events.returncode == 0:
        event_data = json.loads(events.stdout)

        print("\nRecent failed CloudFormation resources:")
        for event in event_data.get("StackEvents", []):
            status = event.get("ResourceStatus", "")
            if status in (
                "CREATE_FAILED",
                "UPDATE_FAILED",
                "DELETE_FAILED",
                "ROLLBACK_FAILED"
            ):
                print(
                    f"Resource: {event.get('LogicalResourceId')}\n"
                    f"Status: {status}\n"
                    f"Reason: {event.get('ResourceStatusReason')}\n"
                    "-----------------------------"
                )

    raise

print(f"Stack {stack_name} deployed successfully.")
