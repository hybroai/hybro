# Upgrading Hybro

Users install Hybro as described in the [README](../README.md). This page covers
upgrade, going back to 0.4.10, and the 0.3 migration.

## Upgrading

**Before you upgrade an install that has data from 0.4.x,** also if it is on 0.5.0 now:

- Chats from 0.4.x keep your messages and the final answers, but the agents' own
  answers behind them are deleted for good. Only 0.4.x can show them. To keep them, or
  to be able to go back, make a backup first: see
  [Going back to 0.4.10](#going-back-to-0410).
- If you go on in a chat from 0.4.x, Hybro no longer knows what was said on 0.4.x.
- If you are still on 0.4.x, answer or reject what agents asked you, in your chats and
  in the **Inbox**, then wait until no chat or session is working or waiting for you.
  After the upgrade, a chat that was not finished takes no new message in the browser,
  and a session's request that was not finished shows as failed.

**Before you upgrade an install with `"auth_mode": "clerk"`** in `~/.hybro/config.json`,
read [An install with Clerk sign-in](#an-install-with-clerk-sign-in). It has its own order
of steps; a plain `hybro upgrade` can leave Hybro open and your chats out of sight.

**Before you upgrade, take `--insecure-no-auth` out** of your startup scripts, aliases
and service files. The release after 0.5.2 no longer has the option, and Hybro does not
start with it: `hybro` stops with `unknown option` (exit status 2) and starts nothing.
A Hybro that is already running keeps running, and `hybro upgrade` works. 0.4.10 needed
the option for an address that other machines reach without sign-in, so on 0.4.10 take it
out right before the upgrade. Now such an address (`--listen`) needs no flag.

**If you want a way back,** make a backup before you upgrade. An older version may not
read the chats that the release after 0.5.2 writes, and Hybro does not convert them back.
[Going back to 0.4.10](#going-back-to-0410) says how to make the backup and how to restore
it; copy `auth.json` too. To go back to 0.5.x, restore it the same way and install the
version you had in step 3. Without going back, the chats from 0.5.x open as before.

```bash
hybro upgrade --check       # report; exits non-zero when a newer release exists
hybro upgrade
```

`hybro upgrade` downloads the newest script, checks it against `SHA256SUMS`, and
replaces itself the way it was installed (through npm for an npm install), then
pulls the new image. A running container is started again on the new image with
the same port and listener. Once a day `hybro` also prints a one-line notice
when a newer release exists; `HYBRO_NO_UPDATE_CHECK=1` turns it off. A checkout
is updated with `git pull` and `./scripts/hybro start --build --recreate`.

**Upgrading to the owner sign-in.** The release that adds the owner account
changes these for every install:

- Sign-in is required on every install. The first visit after the upgrade
  needs the setup link that `hybro` prints, once; no data moves, and the new
  account keeps the chats, sessions and settings of the install. The sessions of
  an install that used Clerk sign-in are not copied.
- Connected clients (MCP clients and scripts on the Client API) are refused
  with 503 `no_account` until the account exists.
- Clerk sign-in and the `?token=` query parameter on the event stream stop
  working; a Clerk token opens nothing. See
  [An install with Clerk sign-in](#an-install-with-clerk-sign-in).
- A public listener (`--listen`) needs no flag. Take `--insecure-no-auth` out before
  the upgrade; see [Upgrading](#upgrading).
- Behind a reverse proxy, set `backend.proxy_hops` so the sign-in cookie is
  marked secure and the sign-in delay counts the browser's address. The proxy
  keeps the `Host` header, or, with `backend.proxy_hops` set, sends an IP
  address as `Host` and the browser's host in `X-Forwarded-Host`; otherwise
  requests are refused: 421
  `unknown_host` when it sends another name, 403 `cross_site_request` on
  changes when it sends an IP address. See
  [the reverse proxy guide](reverse-proxy.md).
- An install reached by a name (a domain, a LAN or a MagicDNS name) must set
  `frontend.server_url` to that address, or every request on it is refused with 421 `unknown_host`.
  Loopback names and IP addresses need no setting.

**Upgrading to the sign-in bound to Hybro's own address.** A sign-in now belongs
to the address you open Hybro at, host and port:

- Every browser signs in once more after the upgrade, with the same email and
  password. A tab that was open during the upgrade may ask twice.
- The sign-ins from before stay in the list of signed-in browsers until you sign
  them out there, or for 30 days. They open nothing.
- A script of yours that signs in as the owner must also send the `browser_token`
  from the answer of `POST /auth/sign-in`, as the header `X-Hybro-Browser-Token`.
  The cookie alone is refused with 401 `not_signed_in`.
- Clients with a client token, over MCP or the Client API, are not affected.

**Both local addresses.** An install on the default listener now holds its port on
`127.0.0.1` and on `::1`; the address stays `http://localhost:<port>`. If another
program already uses the port on `::1`, `hybro upgrade` stops, says so, and prints the
command that starts Hybro again. Your data is not affected.

**The push callback address.** Hybro no longer reads
`backend.a2a_push_callback_base_url`. The file still loads, and the next save drops the
setting. Until now Hybro also answered to the name in it. If you open Hybro by that
name, set `frontend.server_url` to that address before the upgrade, or every request on
it is refused with 421 `unknown_host`:

```json
{ "frontend": { "server_url": "https://hybro.example.com" } }
```

- On the default listener behind a reverse proxy, `backend.proxy_hops` must be set too.
- An install answers to one name. If `frontend.server_url` already has another, choose one.
- A checkout adds that address, with `https://` or `http://`, to
  `backend.frontend_origins` instead, next to the ones it already uses.
- Loopback names and IP addresses need no setting.

**Agents that were left out.** Up to 0.5.2, an agent with old open capability issues was
left out of chat and of the agents a client finds. The upgrade deletes those issues for
good, so such an agent can be selected again. To stop calls to one, set it to
**Deny** under **Permissions**.

**Removed routes.** These were deprecated in 0.5.0 and now answer 404: the three
`/agent/.../capability-issues` routes, `GET /sse/room/{conversation_id}/status` and
`POST /a2a/push/{call_record_id}`.

**Removed pages.** The old page addresses that led to the new ones are gone: those under
`/manage` and `/network`, `/agents/new`, `/rules`, `/connect/clients`, `/connect/mcp` and
`/connect/api`. Update bookmarks to `/agents`, `/groups`, `/permissions`, `/clients` or
`/connect`. The pages `/about` and `/pricing` are gone too.

**Hybro in a frame.** A page of another address can no longer show Hybro in a
frame, also when that page is yours or belongs to an editor's preview. Open Hybro
in a browser tab instead.

### An install with Clerk sign-in

This concerns you only if `~/.hybro/config.json` has `"auth_mode": "clerk"`. The
release after 0.5.2 no longer reads that setting or `admin_user_ids`: the files still
load, a warning names the settings, and the next save drops them. The first start also
takes the Clerk secrets out of `auth.json`. To be able to go back to 0.4.10 with Clerk
sign-in, copy both `config.json` and `auth.json` first, and keep the copy private.

**If you still run 0.4.x, upgrade to 0.5.2 first**, not with `hybro upgrade`, which
installs the newest release:

1. Install the 0.5.2 command: `npm install -g @hybroai/cli@0.5.2`, or put
   `https://github.com/hybroai/hybro/releases/download/v0.5.2/hybro` in place of your
   `hybro` file and make it executable (`chmod 755`).
2. `hybro stop`. If `backend.admin_user_ids` in `config.json` is empty or missing, put
   your Clerk user id in it: without it, the new account does not show your chats. Then
   `hybro start`, with your `--port` and `--listen` if you used them.
3. Create the owner account there, with the setup link or with `hybro owner create`. It
   takes over the administrator in `admin_user_ids`; with several, choose one with
   `--owner-id`.
4. `hybro upgrade`. The account keeps that administrator's chats.

If you skip 0.5.2, the new owner account does not show the chats from before, and
clients need no token: anyone who can reach the port can send work to your agents. Turn
on **Require a client token** on the **Clients** page at once. The same holds after the
migration of a 0.3 install in Clerk mode, which cannot go to 0.5.2 first.

**If you already run 0.5.x in Clerk mode**, upgrade in this order. Clerk mode always
required a client token, also when the switch **Require a client token** is stored as off,
which its **Clients** page does not show. After the upgrade only the switch counts:

1. If there is no owner account yet, create it, as in steps 2 and 3 above.
2. `hybro stop`. If a reverse proxy leads to Hybro, stop the proxy too.
3. `hybro upgrade`, then `hybro start` with your `--port` but without `--listen`, so that
   only this machine reaches Hybro. Until the next step, a program on it may need no token.
4. On the **Clients** page, turn on **Require a client token** if it is off.
5. `hybro stop`, then `hybro start` with your `--port` and `--listen`. Start the proxy again.

If you upgraded in another way, look at the switch at once. While it is off,
`hybro status` and the log of each start warn about it, but only on an install that was
started with `--listen`, not on one that only a reverse proxy opens.

## Going back to 0.4.10

The sessions you see in Hybro stay. The first start of 0.5.1 or later deletes the old
copy of them that 0.4.x used, so you cannot go back to 0.4.x with them. It also
deletes what Hybro never copied: the agents' own answers in old chats; questions that
agents asked and your answers; requests and sessions that could not be read; and what
you sent on 0.4.10, after going back, in a session that was already copied. The log
lists the ids of the sessions that could not be read, and of those you deleted
yourself, as `released_session_not_copied`.
Files that agents returned in the old sessions were never copied either; as before,
Hybro removes them about a day after they were made.

On an install where a Clerk user opened sessions with a client, the start deletes none
of these records. They stay in the database, also those of sessions you deleted in Hybro.

If you need a way back, before the upgrade run `hybro stop`,
[back up the `hybro-data` volume](https://docs.docker.com/engine/storage/volumes/#back-up-restore-or-migrate-data-volumes)
and copy `~/.hybro/config.json`. With `mongodb_url` set, back up that database too.
Then run `hybro upgrade` and `hybro start`, with your `--port` and `--listen` if you
used them; with Clerk sign-in, follow
[its own steps](#an-install-with-clerk-sign-in) instead. To go back, after step 1 below
remove the stopped `hybro` container and restore the backup into an empty `hybro-data` volume, and with `mongodb_url` set that
database too. Then go on with step 2. Everything done after the backup is lost. With a
backup made on 0.5.0, room chat has no memory of earlier turns.

0.4.10 starts without a backup, but room chat then has no memory of earlier turns and
no details of old agent calls, and a question that waited at the upgrade can no longer
be answered. To run it:

1. `hybro stop`.
2. If you copied `~/.hybro/config.json` while you were on 0.4.x, put the copy back.
   Otherwise take out `provider`, `models` and any setting you added since 0.4.x, and
   set up the provider again in **Settings** after step 4. 0.4.10 does not start with a
   setting or a model it does not know.

   If you used Clerk sign-in, put back the copies of `config.json` and `auth.json` that you
   made before the upgrade, also when they are from 0.5.x, and then take the same things out
   of `config.json`. Check that it still has `"auth_mode": "clerk"`: without that, 0.4.10
   has no sign-in.
3. Install the 0.4.10 command: `npm install -g @hybroai/cli@0.4.10`, or put
   `https://github.com/hybroai/hybro/releases/download/v0.4.10/hybro` in place of
   your `hybro` file and make it executable (`chmod 755`).
4. `hybro start`, with your `--port` and `--listen` if you used them.

A message sent again on the other version may run again. Unless its
`config.json` has Clerk mode, which a save on a newer release drops, 0.4.10 has no
sign-in and refuses a `--listen` address that other machines reach unless you add
`--insecure-no-auth`; anyone who reaches the port then controls Hybro.

## Upgrading from 0.3

Hybro 0.3 ran a Compose stack whose data lives in the `hybro_mongo_data` and
`hybro_room_files` volumes (`hybro-dev_*` for a checkout). The first `hybro`
after upgrading finds them, starts nothing, and offers two choices:

```bash
hybro upgrade      # copy the 0.3 data into the new volume
hybro --fresh      # or start with an empty volume and keep the old data aside
```

npm users get there with the 0.3 command `hybro upgrade`, which installs the
0.4 script. A 0.3 install from a release archive installs the new script with
`curl -fsSL https://hybro.ai/install.sh | sh` instead; only the 0.4.0 release has
the archives that 0.3's `hybro upgrade` downloads. The migration stops the 0.3 containers, checks that Docker has twice
the 0.3 data size free, copies MongoDB and room files into `hybro-data` from
read-only mounts, opens the copy, records the document count of each collection
in `/data/hybro-volume.json`, and starts Hybro. Redis data is not migrated; it
held only transient state. `config.json` and `auth.json` stay where they are.
If the 0.3 install used a custom app port, the output shows the `--port` value
that keeps it.

The 0.3 volumes are only read, never changed. An interrupted or failed migration
leaves the new volume without its completion marker; the next `hybro` notices
it and `hybro upgrade` starts the copy over. After checking your data, remove
the 0.3 containers, volumes, and images with:

```bash
hybro cleanup-old
```

**Rollback to 0.3**

1. `hybro stop`.
2. Remove `admin_user_ids` from `config.json` if you set it, because 0.3 rejects
   unknown keys. 0.3 requires a configured model provider.
3. Reinstall 0.3.0 with `npm install -g @hybroai/cli@0.3.0`, or unpack the
   `hybro-0.3.0-<platform>.tar.gz` archive from the 0.3.0 release, then run
   `hybro start`.

0.3 finds its data as it was at the migration. Rooms, sessions, and agents
created in 0.4 are not carried back.
