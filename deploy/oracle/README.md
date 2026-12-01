# Run the trading app on Oracle Cloud (Always Free)

The full app (US board, scorecard, Portfolio with the simulated broker, India
board, Trader tools) runs 24/7 on a free Oracle Cloud machine, behind HTTPS
and a password, so you can open it on your phone with your PC turned off.

Total time: about 30 minutes, most of it Oracle sign-up and the install.

## 1. Create the Oracle Cloud account (you)

1. Go to <https://www.oracle.com/cloud/free/> and sign up. Oracle asks for a
   card to verify you; Always Free resources are not charged.
2. Pick a **home region** close to you (for India: Mumbai or Hyderabad). It
   cannot be changed later, and Always Free machines live there.

## 2. Create the machine (you)

In the Oracle console: **Compute → Instances → Create instance**.

| Setting | Choose |
| --- | --- |
| Name | `trading-app` |
| Image | **Canonical Ubuntu 24.04** (Change image → Ubuntu) |
| Shape | **Ampere → VM.Standard.A1.Flex**, 1 OCPU, 6 GB memory ("Always Free-eligible") |
| Networking | keep the defaults (new VCN, public subnet, **assign a public IPv4 address**) |
| SSH keys | **Generate a key pair for me → Save private key** (keep this file safe) |

Click **Create** and wait until it says *Running*. Copy its **Public IP address**.

If Oracle says *Out of capacity* for the Ampere shape, try another
availability domain, or try again later, or use **VM.Standard.E2.1.Micro**
(also Always Free; only 1 GB memory, slower, the setup adds swap for it).

## 3. Open the web ports in Oracle's firewall (you)

On the instance page: click the **subnet** → its **Default Security List** →
**Add Ingress Rules**, twice:

| Source CIDR | IP protocol | Destination port |
| --- | --- | --- |
| `0.0.0.0/0` | TCP | `80` |
| `0.0.0.0/0` | TCP | `443` |

(Port 22 for SSH is already open.) The setup script opens the same ports on
the machine itself.

## 4. Log in to the machine from Windows (you)

In PowerShell, with the private key you saved (adjust the path):

```powershell
icacls "C:\Users\Admin\Downloads\ssh-key.key" /inheritance:r /grant:r "$($env:USERNAME):R"
ssh -i "C:\Users\Admin\Downloads\ssh-key.key" ubuntu@<PUBLIC_IP>
```

Type `yes` the first time.

## 5. Run the setup (you type, the script does the rest)

On the machine:

```bash
curl -fsSL https://raw.githubusercontent.com/Tushar10823/trading-system/feat/unified-app/deploy/oracle/setup.sh -o setup.sh
bash setup.sh
```

It asks for four things, typed **on the server only**:

1. **Alpaca paper API key ID and secret**: from app.alpaca.markets → Paper
   account → API keys. They are only used for market data and reading the
   paper account; the app never sends Alpaca orders unless you start it with
   `--us-auto-trade`. They are saved in `~/trading-system/bot/.env` (only
   your user can read it).
2. **SEC identity**: your name and email, as on your PC
   (`trader/config.json`).
3. **Budget**: e.g. `100`.
4. **App password** (twice): the one you will type on your phone. Only a
   salted hash of it is stored, in `/etc/trading-app.env` (root only).

At the end it prints your address, like `https://140-238-1-2.sslip.io`.

## 6. Open it on your phone

Open that address, log in, and add it to your home screen. The first visit
can take a minute while the HTTPS certificate is issued. You stay logged in
for 30 days on each device.

## 7. Bring your PC's data across (optional)

The server starts with empty paper books and scorecard. To continue with the
ones on your PC (the $100 simulated account, the scorecard), stop the app on
your PC first, then in PowerShell from `E:\AI\trading-system`:

```powershell
$key = "C:\Users\Admin\Downloads\ssh-key.key"; $ip = "<PUBLIC_IP>"
scp -i $key trader\sim_account.json trader\targets.json trader\orders.json "ubuntu@${ip}:~/trading-system/trader/"
scp -i $key bot\output\call_scorecard.json bot\output\internal_paper.json bot\output\india_paper.json bot\output\india_paper_small.json "ubuntu@${ip}:~/trading-system/bot/output/"
ssh -i $key ubuntu@$ip "sudo systemctl restart trading-app"
```

From then on, treat the **server** as the real one. If you also run `app.py`
on your PC, it keeps its own separate books.

## Everyday commands (on the server)

| What | Command |
| --- | --- |
| Live log | `journalctl -u trading-app -f` |
| Restart | `sudo systemctl restart trading-app` |
| Update to the latest code | `bash ~/trading-system/deploy/oracle/update.sh` |
| Change the password | `sudo rm /etc/trading-app.env && bash setup.sh` |
| Log every device out | change `TRADING_APP_SECRET` in `/etc/trading-app.env`, restart |
| Stop for good | `sudo systemctl disable --now trading-app` |

After `feat/unified-app` is merged, switch the server to `main`:
`cd ~/trading-system && git checkout main && bash deploy/oracle/update.sh`.

## Good to know

- **Paper only.** The simulated broker never talks to a broker; Alpaca keys
  are for data. Nothing here is financial advice.
- **Oracle can reclaim idle Always Free machines.** Oracle's terms allow it
  to stop Always Free instances it considers idle for a week. If that
  worries you, upgrading the account to Pay As You Go keeps Always Free
  resources free and removes that rule.
- **Security**: the app listens only on the machine itself; Caddy is the only
  thing facing the internet (HTTPS, automatic certificates). Use a long
  password; 8 wrong tries lock an address out for 15 minutes.
- **The `sslip.io` address** maps to your machine's IP. If you own a domain,
  point it at the IP and re-run with `APP_HOST=trade.yourdomain.com bash setup.sh`.
