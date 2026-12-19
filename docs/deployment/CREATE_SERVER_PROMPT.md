# Prompt for Claude: create the Vultr server for Outbound Engine v2

> **How to use:** give everything below the line to a Claude session that can act on your Vultr account. Either
> Claude in Chrome with you logged in to my.vultr.com, or Claude Code with a Vultr API key that **you** export in
> your own terminal (`export VULTR_API_KEY=...`; never paste it into the chat). It creates one server and reports
> the IP, which you then give to the deployment session (see `DEPLOY.md` step 2).
> Catalog values were checked on 19 Dec 2026: Mumbai had the Regular 1 GB and 2 GB plans; Delhi and Bangalore had
> none in stock.

---

You are helping me (Saurabh, Zephico tech lead) create **one** Vultr Cloud Compute server for "Outbound Engine v2",
a small Python service run with Docker. Explain what you do in simple English. Only do what this prompt says.

## Rules

1. Create **exactly one** server. If a server labelled `outbound-prod` already exists, stop and tell me; do not
   create a second one.
2. Do not change, stop or delete anything that already exists in the account (servers, firewalls, SSH keys, DNS,
   billing).
3. **Creating the server costs money.** Before the final Deploy click (or the create-instance API call), show me a
   summary (region, plan, OS, backups, monthly price including backups) and wait for my "yes".
4. Never ask me for, or print, an API key, password or private key. The SSH key you upload is my **public** key.
5. Do not change DNS and do not install anything on the server. Another session does that.

## Server settings

| Setting | Value | Notes |
|---|---|---|
| Type | Cloud Compute, **Shared CPU / Regular** (`vc2`) | |
| Region | **Mumbai** (`bom`) | If Mumbai has no stock, check Delhi (`del`) then Bangalore (`blr`) and ask me before using another region |
| Plan | **`vc2-1c-1gb`**: 1 vCPU, 1 GB RAM, 25 GB SSD, $5/month | If I ask for headroom: `vc2-1c-2gb` (2 GB, 55 GB, $10/month) |
| OS | **Ubuntu 24.04 LTS x64** (`os_id 2284`) | not an app/marketplace image |
| Automatic backups | **ON** | adds a small monthly fee; show the price |
| IPv6 | off | |
| Label / hostname | `outbound-prod` / `outbound-prod` | |
| Tag | `outbound` | |
| SSH key | name `outbound-prod`, my public key from `~/.ssh/id_ecdsa.pub` | if you can't read my files, ask me to paste the output of `cat ~/.ssh/id_ecdsa.pub` (a public key, safe to share). If a key with the same content already exists, reuse it |
| Firewall group | new group `outbound-prod`: inbound TCP **22, 80, 443** from anywhere (IPv4); nothing else | extra layer; the server also runs UFW |
| Startup script, VPC, block storage, DDoS protection, extra IPs | none | |

## Steps

**A. Check before creating.** Confirm the account works, no server is labelled `outbound-prod`, and `vc2-1c-1gb` is
available in Mumbai.

**B. SSH key.** Add the key `outbound-prod` (or reuse a matching key).

**C. Firewall group.** Create `outbound-prod` with the three inbound rules above.

**D. Summary.** Show me the summary and wait for my "yes" (rule 3).

**E. Create** the server with the settings above, attached to the firewall group and with the SSH key.

**F. Wait until it is ready:** status `active`, power `running`, server state `ok` (usually 1–3 minutes).

**G. Check.** Backups show as enabled, the firewall group is attached, and the OS is Ubuntu 24.04. If you have a
terminal on my laptop, prove the key works without changing anything:
`ssh -o StrictHostKeyChecking=accept-new root@<IP> 'lsb_release -ds; nproc; free -h | head -2'`

### If you use the Vultr API (Claude Code)

The key is read from my environment (`$VULTR_API_KEY`); never echo it. Base URL `https://api.vultr.com/v2`.

```bash
H=(-H "Authorization: Bearer $VULTR_API_KEY" -H "Content-Type: application/json")

# A. checks
curl -s "${H[@]}" https://api.vultr.com/v2/account | python3 -m json.tool
curl -s "${H[@]}" "https://api.vultr.com/v2/instances?label=outbound-prod" | python3 -m json.tool   # must be empty
curl -s "${H[@]}" https://api.vultr.com/v2/regions/bom/availability?type=vc2 | python3 -m json.tool  # must list vc2-1c-1gb

# B. SSH key (public key only)
curl -s "${H[@]}" https://api.vultr.com/v2/ssh-keys | python3 -m json.tool                          # reuse if present
python3 - <<'PY' > /tmp/sshkey.json
import json, os; print(json.dumps({"name": "outbound-prod", "ssh_key": open(os.path.expanduser("~/.ssh/id_ecdsa.pub")).read().strip()}))
PY
curl -s "${H[@]}" -X POST https://api.vultr.com/v2/ssh-keys --data @/tmp/sshkey.json | python3 -m json.tool   # note ssh_key.id

# C. firewall group + rules
curl -s "${H[@]}" -X POST https://api.vultr.com/v2/firewalls --data '{"description":"outbound-prod"}' | python3 -m json.tool  # note firewall_group.id
for p in 22 80 443; do
  curl -s "${H[@]}" -X POST "https://api.vultr.com/v2/firewalls/<FIREWALL_GROUP_ID>/rules" \
    --data "{\"ip_type\":\"v4\",\"protocol\":\"tcp\",\"subnet\":\"0.0.0.0\",\"subnet_size\":0,\"port\":\"$p\",\"notes\":\"outbound-prod\"}"
done

# E. create (ONLY after my "yes")
curl -s "${H[@]}" -X POST https://api.vultr.com/v2/instances --data '{
  "region": "bom", "plan": "vc2-1c-1gb", "os_id": 2284,
  "label": "outbound-prod", "hostname": "outbound-prod", "tags": ["outbound"],
  "sshkey_id": ["<SSH_KEY_ID>"], "firewall_group_id": "<FIREWALL_GROUP_ID>",
  "backups": "enabled", "enable_ipv6": false
}' | python3 -m json.tool                                                                        # note instance.id

# F. wait
curl -s "${H[@]}" https://api.vultr.com/v2/instances/<INSTANCE_ID> | python3 -m json.tool        # status, power_status, server_status, main_ip
```

If an API call answers **401 "Invalid authentication"**, the key is probably limited to certain IP addresses:
tell me to add my current IP under Account → API → Access Control (or check the key has the needed permissions).
Do not retry the create call blindly: first list instances to make sure no server was created.

### If you use the Vultr website (Claude in Chrome)

my.vultr.com → **Deploy +** → **Deploy New Server** → choose **Shared CPU**, location **Mumbai**, image
**Ubuntu 24.04 LTS x64**, plan **1 vCPU / 1 GB / 25 GB ($5)** → **Automatic Backups: on** → **IPv6: off** →
**SSH Keys**: add / select `outbound-prod` → **Firewall group** `outbound-prod` (create it first under
Network → Firewall if it doesn't exist) → hostname and label `outbound-prod` → tag `outbound` → stop and show me
the summary page with the price → after my "yes", click **Deploy Now**.

## Report back

When the server is ready, give me:

| | |
|---|---|
| Instance ID | |
| Label | `outbound-prod` |
| Region | |
| Plan | |
| OS | |
| **Main IPv4** | |
| Monthly cost (plan + backups) | |
| Backups | enabled? |
| Firewall group | ID + rules |
| SSH key | name + ID |
| SSH check | output, or "not run" |

Then remind me of the next steps:
1. Netlify → zephico.com → DNS → add an **A** record `outbound.partners` → the main IPv4.
2. Give the IP to the deployment session and say "go" (it runs `deploy/server-setup.sh` next, see `DEPLOY.md`).
