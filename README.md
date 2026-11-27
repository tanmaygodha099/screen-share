# ShareCast: wireless screen sharing with a passcode

A room screen shows a 6-digit passcode. Presenters open a web page, enter the passcode, and share their screen to it from the browser. Nothing needs to be installed.

There are two versions:

| Folder | Runs on | Use it when |
|---|---|---|
| [`web/`](web/) | **Vercel** or any static host | You want a public link that works from anywhere |
| [`local/`](local/) | A Windows/Mac/Linux PC with Python | You want everything on your own network, without internet |

## Cloud version (`web/`, deployed on Vercel)

- **Room screen:** `https://<your-app>.vercel.app/display` → **Start display**
- **Presenters:** `https://<your-app>.vercel.app/`, or scan the QR code on the screen

`vercel.json` already tells Vercel to serve the `web/` folder as a static site. Import the repo into Vercel and it deploys with no settings to change.

How it works: the display registers on the free [PeerJS](https://peerjs.com) connection service under an ID derived from its passcode. Presenters use the passcode to find it. The screen video then goes **directly between the two browsers** over WebRTC, which is encrypted. On networks that block direct connections, PeerJS's free relay (TURN) servers carry it.

## Local version (`local/`)

```
cd local
start.bat            (or: pip install -r requirements.txt && python server.py)
```
Open the two URLs it prints, and accept the self-signed certificate warning once on each device. This version also has brute-force protection: 5 wrong passcodes lock that device out for 2 minutes.

## Features
- 6-digit random passcode and a QR code. By default the passcode changes after every session.
- Up to 4 presenters at once, with automatic single, split and quad layouts. Double-click a screen to show only that one.
- Presenters can pause and resume, change which window they share, share audio, and choose a mode for sharp text or for smooth video.
- Host toolbar (move the mouse on the display): Lock, New passcode, Fit/Fill, Pin join code, Fullscreen, Remove a presenter.
- Survives tab switching and brief network drops: links reconnect and the video link repairs itself.

## Limits
- Sharing works from desktop browsers: Chrome, Edge, Firefox, Safari. Phones and tablets can't capture their screen from a browser.
- The cloud version depends on the free public PeerJS service and its relay servers, which come with no uptime guarantee. For production use, run your own [PeerServer](https://github.com/peers/peerjs-server) and TURN server.
- A 6-digit code can't be rate-limited in the cloud version. Use **Lock** once everyone has joined, and keep "new passcode after every session" on.
