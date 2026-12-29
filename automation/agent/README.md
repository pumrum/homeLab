# automation-agent

Lets Home Assistant schedule and start jobs on the robot over MQTT. A small
listener stays signed in with the `robot` user and starts a job when asked, in
that user's desktop session, which Edge needs. Windows Task Scheduler only starts
the listener at sign-in.

- Home Assistant gets a **Run** button and a **state** sensor per job, automatically
  through MQTT discovery. The sensor shows `idle`, `running`, `PASS`, or `FAIL`.
- Only jobs listed in the private config can run. A message's content is never
  used beyond the word `run`, so nothing on the broker can run other commands.
- One job runs at a time. A press while that job is running or waiting is ignored.
- Jobs send their own PASS or FAIL notification as usual. If a job hangs past its
  limit or can't start, the agent stops it and sends the FAIL instead. The
  `[notifications.job_failed]` block in its config can change those words.
- If the robot is off or the agent is down when a schedule fires, that run is
  **missed**, not caught up. The sensor shows unavailable; see the optional alert.

| Topic | Use |
| --- | --- |
| `<prefix>/<job>/run` | Send `run` to start the job. Don't retain it |
| `<prefix>/<job>/state` | `idle`, `running`, `PASS`, or `FAIL` |
| `<prefix>/agent/status` | `online` or `offline` |
| `<prefix>/agent/update` | Send `update` to update the code. Don't retain it |
| `<prefix>/agent/version` | The running commit |

## Prepare the broker

These steps are for Home Assistant's Mosquitto broker, and start with plain MQTT on
port 1883. Only do this on a private network: never forward an MQTT port on your
router. The login and messages aren't encrypted, so give the robot a login that's
used for nothing else. To add protection later, see [Harden the
connection](#harden-the-connection).

**1. Check the port.** Under the broker's **Network** settings, keep 1883 set. The
other ports aren't used yet, so you can clear them.

**2. Create a login just for the robot.** In Home Assistant, go to **Settings >
People > Users** and add a non-admin, local-only user with a long random password.

**3. Check the connection.** Confirm the MQTT integration shows as connected.

## Set up

Sign in as the user that will run the jobs (e.g. `robot`), then:

**1. Store the MQTT login.** The prompt hides what you type:

```powershell
cd C:\src\homeLab\automation
uv sync
uv run python -c "import getpass, keyring; keyring.set_password('automation/mqtt', input('MQTT user: '), getpass.getpass('MQTT password: '))"
```

**2. Create the config:**

```powershell
New-Item -ItemType Directory C:\automation\agent -Force | Out-Null
Copy-Item agent\config.example.toml C:\automation\agent\config.toml
notepad C:\automation\agent\config.toml
```

Fill in the broker's IP address or host name and one `[[jobs]]` block per job. Use a
different `topic_prefix` on a test machine, such as `automation-test`, so it can't
react to the real schedule or disturb the robot's connection. If you limited the
login, add matching lines for that prefix to `accesscontrollist` too.

**3. Run it by hand and check:**

```powershell
uv run automation-agent
```

The window should say `connected to MQTT`, after a warning that TLS is off. If it
says `can't connect`, the message gives the reason: check the address and port first.
With TLS on, a certificate verify failure means a wrong host name, or a private CA
without `ca_file`. A `connection refused` message from the broker usually means a
wrong login. In Home Assistant, the **Automation robot** device appears under the
MQTT integration. Press a job's Run button and watch its sensor go to `running` and
then `PASS` or `FAIL`, where it stays until the next run or an agent restart. Stop
the agent with Ctrl+C. Its log is `C:\automation\agent\logs\agent.log`.

**4. On the robot only, start it at sign-in:**

```powershell
$ws = "C:\src\homeLab\automation"
$a = New-ScheduledTaskAction -Execute "$ws\.venv\Scripts\automation-agent.exe" -WorkingDirectory $ws
$t = New-ScheduledTaskTrigger -AtLogOn -User "$env:COMPUTERNAME\robot"
$s = New-ScheduledTaskSettingsSet -ExecutionTimeLimit ([TimeSpan]::Zero) -MultipleInstances IgnoreNew `
  -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1)
$p = New-ScheduledTaskPrincipal -UserId "$env:COMPUTERNAME\robot" -LogonType Interactive -RunLevel Limited
Register-ScheduledTask -TaskName "automation-agent" -Action $a -Trigger $t -Settings $s -Principal $p
Start-ScheduledTask -TaskName "automation-agent"
```

To use the **Update** button, register its helper task too. See [Update the
code](#update-the-code).

**5. Add the schedule in Home Assistant.** Go to **Settings > Automations & scenes
> Create automation > Edit in YAML**:

```yaml
alias: Run <job>
mode: single
triggers:
  - trigger: time
    at: "08:00:00"
actions:
  - action: mqtt.publish
    data:
      topic: automation/<job>/run
      payload: run
```

**6. Remove the job's old Task Scheduler entry,** if it has one, so it can't also
run on its own:

```powershell
Unregister-ScheduledTask -TaskName "<old task name>" -Confirm:$false
```

## Optional: alert when the robot can't take jobs

Missed runs are silent, so this tells you when the agent has been down for a while.
Check the sensor's real entity ID under the device first.

```yaml
alias: Automation robot unavailable
triggers:
  - trigger: state
    entity_id: sensor.<job_state_sensor>
    to: unavailable
    for: "00:10:00"
actions:
  - action: notify.mobile_app
    data:
      title: Automation robot
      message: Offline
```

## Harden the connection

Do these once the plain setup works, and try them on a test machine first. They need
config and broker changes only. Check the broker's **Documentation** tab too, since
its options can change between versions.

### Limit what the login can do

Set the broker's `customize` option to active, and create these two files in Home
Assistant's `/share/mosquitto/` folder. Every login needs an entry once this is on,
so keep the first two blocks or Home Assistant loses its connection.

`acl.conf`:

```text
acl_file /share/mosquitto/accesscontrollist
```

`accesscontrollist`, with `<robot user>` replaced by the robot's login:

```text
user addons
topic readwrite #

user homeassistant
topic readwrite #

user <robot user>
topic read automation/+/run
topic write automation/+/state
topic write automation/agent/status
topic read automation/agent/update
topic write automation/agent/version
topic write homeassistant/#
```

Restart the broker, and confirm the MQTT integration still shows as connected.

### Add TLS

With TLS on, the agent checks the broker's certificate and host name.

**1. Get a certificate** for the host name the robot will connect to, and put its
files in Home Assistant's `/ssl` folder. Use a host name, not an IP address.

- **A publicly trusted certificate (simplest):** for example from Home Assistant's
  Let's Encrypt app. Windows already trusts it, so the agent doesn't need `ca_file`.
  Your network must resolve the name to Home Assistant's local address.
- **Your own CA:** the certificate needs the host name as a subject alternative name
  and `serverAuth` usage. Copy the CA's public certificate (never its key) to
  `C:\automation\agent\mqtt-ca.crt` and set `ca_file`. Renew it before it expires.

  ```bash
  openssl ecparam -genkey -name prime256v1 -out privkey.pem
  openssl req -new -key privkey.pem -subj "/CN=<host name>" -out broker.csr
  printf 'subjectAltName=DNS:<host name>\nextendedKeyUsage=serverAuth\nkeyUsage=critical,digitalSignature\n' > broker.ext
  openssl x509 -req -in broker.csr -CA ca.crt -CAkey ca.key -CAcreateserial -days 365 -sha256 -extfile broker.ext -out fullchain.pem
  ```

**2. Turn TLS on at the broker.** In the broker's **Configuration**, set `certfile`
and `keyfile` to those file names (e.g. `fullchain.pem` and `privkey.pem`), and
restart it. Under **Network**, set 8883 too.

**3. Switch the agent.** In `C:\automation\agent\config.toml`, set `host` to the name
on the certificate, `port = 8883`, and `tls = true`, then restart the agent and check
that it connects without the TLS warning.

**4. Close the other ports.** Under **Network**, clear 1883, 1884, and 8884, leaving
only 8883. Home Assistant itself still connects over its internal network, as long
as the MQTT integration's broker is `core-mosquitto`. Check that first, and check
that no other device on your network uses 1883. Don't forward 8883 on your router.

## Add a job

Add a `[[jobs]]` block to `C:\automation\agent\config.toml` and restart the agent
(step below). Its button and sensor appear by themselves. Add a Home Assistant
schedule as in step 5.

## Update the code

### From Home Assistant

The **Update** button on the device updates the code without signing in to the
machine, and the **Version** sensor shows the running commit. It takes about a minute
or so, and the device shows as unavailable until the agent is back.

- **It updates only when you press it.** Merging to `main` changes nothing on the
  robot until then. It pulls the branch that's checked out, so check that's `main`
  when you set it up: `git branch --show-current`.
- **It's refused while a job is running or waiting.** The press is logged, and you
  press it again afterward. A schedule that fires during the update is missed.
- **It sends a notification,** titled `agent update`, with `PASS` or `FAIL`, unless the
  `[notifications.update_pass]` and `[notifications.update_fail]` blocks change the words.
  Details are in `C:\automation\agent\logs\update.log`.
- **If the pull or sync fails,** the helper goes back to the previous commit if it
  had moved, syncs again, and restarts the agent, which sends the `FAIL`.
- **If the new code stops the agent from starting or connecting,** nothing can report
  it and the button is gone. The device stays unavailable and you need to sign in to
  fix it, so consider the optional alert above. To go back, follow [By
  hand](#by-hand), using `git reset --keep <last good commit>` in place of the pull.
- **The message can't choose what runs.** The only word accepted is `update`, which
  starts a fixed task that takes no input. Someone with the MQTT login could only make
  the robot update to what's already on the checked-out branch.

**Set it up once on each machine,** signed in as the user that runs the agent. The
agent's own task must be registered too, because the helper stops and starts that
task. If an agent was started by hand, the helper won't stop it, and you get a `FAIL`
after 5 minutes.

```powershell
$ws = "C:\src\homeLab\automation"
$a = New-ScheduledTaskAction -Execute "powershell.exe" -WorkingDirectory $ws `
  -Argument "-NoProfile -NonInteractive -ExecutionPolicy Bypass -File `"$ws\agent\update_agent.ps1`""
$s = New-ScheduledTaskSettingsSet -ExecutionTimeLimit (New-TimeSpan -Minutes 15) -MultipleInstances IgnoreNew
$p = New-ScheduledTaskPrincipal -UserId "$env:COMPUTERNAME\robot" -LogonType Interactive -RunLevel Limited
Register-ScheduledTask -TaskName "automation-agent-update" -Action $a -Settings $s -Principal $p
```

The task has no trigger, so it only runs when the agent asks. `-ExecutionPolicy
Bypass` applies to this one script, which Windows' default policy would otherwise
refuse to run.

Until the helper is registered, pressing **Update** only logs an error and sends a
`FAIL`.

If you get a `FAIL` with nothing new in `update.log`, the script didn't run. Check
the task with `Get-ScheduledTaskInfo -TaskName "automation-agent-update"`. A
`LastTaskResult` of `4294770688` means PowerShell couldn't find the script, for
example because the checkout is on a commit from before it existed.

### By hand

The running agent locks its files, so stop it before `uv sync`, at a time when no
job is running:

```powershell
Stop-ScheduledTask -TaskName "automation-agent"
cd C:\src\homeLab; git switch main; git pull --ff-only
cd automation; uv sync
Start-ScheduledTask -TaskName "automation-agent"
```

Stopping the agent while a job runs leaves that job running without reporting its
state, so check the sensor first.

### If the workspace folder moves

Both scheduled tasks hold the workspace's full path, and `.venv` can't be moved. So
when the folder moves within the repo, as it did from `scripts\automation` to
`automation`, each machine needs these steps once. Until then its **Update** button
sends a `FAIL` and goes back to the commit it had, and jobs keep running from there.

Sign in as the user that runs the agent. Check that no job is running, and close any
other terminal or editor that's open in the old folder.

**1. Get the code and build the new environment:**

```powershell
Stop-ScheduledTask -TaskName "automation-agent"
cd C:\src\homeLab; git switch main; git pull --ff-only
cd automation; uv sync

```

**2. Point both tasks at the new folder.** This changes only what they run. Their
trigger and settings stay the same. If a machine never had the update helper, leave out
the `automation-agent-update` line:

```powershell
$ws = "C:\src\homeLab\automation"
$agent = New-ScheduledTaskAction -Execute "$ws\.venv\Scripts\automation-agent.exe" -WorkingDirectory $ws
$update = New-ScheduledTaskAction -Execute "powershell.exe" -WorkingDirectory $ws `
  -Argument "-NoProfile -NonInteractive -ExecutionPolicy Bypass -File `"$ws\agent\update_agent.ps1`""
Set-ScheduledTask -TaskName "automation-agent" -Action $agent
Set-ScheduledTask -TaskName "automation-agent-update" -Action $update
(Get-ScheduledTask -TaskName "automation-agent*").Actions | Format-List Execute, Arguments, WorkingDirectory
Start-ScheduledTask -TaskName "automation-agent"

```

Every path it lists should be in the new folder.

**3. Check it in Home Assistant.** The device comes back, **Version** shows the new
commit, a job's **Run** button works, and **Update** sends a `PASS`. Then restart the
machine, and check that the device comes back by itself.

**4. Remove what's left of the old folder,** once all of that works. Git leaves behind
the files it ignores: the old `.venv`, caches, and anything in `triage`. Look first,
and move out anything you want to keep:

```powershell
cd C:\src\homeLab
Get-ChildItem scripts\automation -Force -Recurse -File | Where-Object FullName -notlike "*\.venv\*" | Select-Object FullName

```

Then delete it:

```powershell
Remove-Item C:\src\homeLab\scripts\automation -Recurse -Force

```

To go back to a commit from before the move, do steps 1 and 2 with that commit and the
old folder. Nothing in `C:\automation` changes either way.

## Remove a job from Home Assistant

Discovery messages are retained on the broker. To remove a job's button and sensor,
use **Delete** on the device or entity under the MQTT integration, or publish an
empty retained message to its `homeassistant/.../config` topics.
