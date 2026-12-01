# Run the trading app on Google Cloud (free tier e2-micro)

The full app (US board, scorecard, Portfolio with the simulated broker, India
board, Trader tools) runs 24/7 on Google Cloud's free e2-micro machine, behind
HTTPS and a password, so you can open it on your phone with your PC off.

Total time: about 30–40 minutes (the Python install is slow on this small machine).

> Free-tier rules change. Before you start, read Google's current list at
> <https://cloud.google.com/free/docs/free-cloud-features#compute> and set the
> budget alert in step 1, so any charge shows up as an email, not a surprise.

## 1. Create the Google Cloud account and a budget alert (you)

1. Go to <https://console.cloud.google.com/freetrial> and sign in with your
   Google account. Google asks for a card to verify you.
2. Create a project (top bar → project picker → **New project**), e.g. `trading-app`.
3. **Billing → Budgets & alerts → Create budget**: amount **$1**, alerts at 50%
   and 100%. You get an email if anything starts costing money.

## 2. Create the machine (you)

**Compute Engine → VM instances → Create instance** (enable the Compute Engine
API if asked). The free tier only covers these exact choices:

| Setting | Choose |
| --- | --- |
| Name | `trading-app` |
| Region | **us-west1 (Oregon)**, **us-central1 (Iowa)** or **us-east1 (South Carolina)**: only these are free |
| Machine type | **E2 → e2-micro** (2 shared vCPU, 1 GB memory) |
| Boot disk | **Change → Ubuntu → Ubuntu 24.04 LTS (x86/64)**, disk type **Standard persistent disk**, size **30 GB** (the default "Balanced" disk is not free) |
| Firewall | tick **Allow HTTP traffic** and **Allow HTTPS traffic** |

Click **Create** and wait for the green tick. Note the **External IP**.

About the address: Google charges for some external IPv4 addresses. Check
that your free-tier VM's address is covered on the page linked above, and
watch the budget alert for the first days. Keep the IP **ephemeral** (the
default) rather than reserving a static one. It stays the same while the
machine keeps running; if you ever stop and start it, re-run `setup.sh` so
the HTTPS address follows the new IP.

## 3. Firewall (already done if you ticked the two boxes)

If you forgot: **VPC network → Firewall → Create firewall rule**: direction
*Ingress*, targets *All instances in the network*, source `0.0.0.0/0`,
protocol TCP, ports `80,443`.

## 4. Open a terminal on the machine (you)

On the VM instances list, click **SSH** next to `trading-app`. A terminal opens
in your browser; no key files needed.

## 5. Run the setup (you type, the script does the rest)

In that terminal:

```bash
curl -fsSL https://raw.githubusercontent.com/Tushar10823/trading-system/feat/unified-app/deploy/oracle/setup.sh -o setup.sh
bash setup.sh
```

It adds 2 GB of swap first (the machine has only 1 GB of memory), then
installs everything; the Python packages take 10–20 minutes here. It asks for
four things, typed **on the server only**:

1. **Alpaca paper API key ID and secret** (app.alpaca.markets → Paper account →
   API keys). Used for market data and reading the paper account only; no
   Alpaca orders are sent unless you start the app with `--us-auto-trade`.
2. **SEC identity**: your name and email.
3. **Budget**: e.g. `100`.
4. **App password** (twice): the one you will type on your phone. Only a
   salted hash is stored.

At the end it prints your address, like `https://34-82-1-2.sslip.io`.

## 6. Open it on your phone

Open the address, log in with your password, and add it to your home screen.
The first visit can take a minute while the HTTPS certificate is issued.

## 7. Bring your PC's data across (optional)

Stop the app on your PC first. Browser SSH has an **Upload file** button (gear
or ⋮ menu at the top right): upload these from `E:\AI\trading-system`:

- `trader\sim_account.json`, `trader\targets.json`, `trader\orders.json`
- `bot\output\call_scorecard.json`, `bot\output\internal_paper.json`,
  `bot\output\india_paper.json`, `bot\output\india_paper_small.json`

They land in your home folder. Then move them into place and restart:

```bash
mv ~/sim_account.json ~/targets.json ~/orders.json ~/trading-system/trader/
mv ~/call_scorecard.json ~/internal_paper.json ~/india_paper.json ~/india_paper_small.json ~/trading-system/bot/output/
sudo systemctl restart trading-app
```

From then on, treat the **server** as the real one.

## Everyday commands (in the SSH terminal)

| What | Command |
| --- | --- |
| Live log | `journalctl -u trading-app -f` |
| Restart | `sudo systemctl restart trading-app` |
| Update to the latest code | `bash ~/trading-system/deploy/oracle/update.sh` |
| Change the password | `sudo rm /etc/trading-app.env && bash setup.sh` |
| Stop for good | `sudo systemctl disable --now trading-app` |

## Good to know

- **Speed**: e2-micro is small. Scans and pages are slower than on your PC,
  and running both boards is the heaviest load. If it struggles, run the US
  board only: edit `/etc/systemd/system/trading-app.service`, add `--no-india`
  to the `ExecStart` line, then `sudo systemctl daemon-reload && sudo systemctl restart trading-app`.
- **Data out**: the free tier includes 1 GB of outbound traffic a month.
  Opening the app on your phone a few times a day stays well under it;
  leaving a board open on screen all day, every day, could go over.
- **Paper only.** The simulated broker never talks to a broker. Not
  financial advice.
- **Security**: the app listens only inside the machine; Caddy (HTTPS) is the
  only thing facing the internet. 8 wrong passwords lock an address out for
  15 minutes.
