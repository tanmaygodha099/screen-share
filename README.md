# ShareCast: wireless screen sharing with a passcode

A small, self-hosted take on the "Wireless Presentation" feature: a room screen shows a 6-digit passcode, and presenters share their screen to it from a browser. Nothing needs to be installed on the presenters' laptops.

## Run

```
start.bat            (or: pip install -r requirements.txt && python server.py)
```

The console prints two URLs:

| Device | Open |
|---|---|
| PC connected to the TV / projector | `https://<this-PC-IP>:8443/display` → click **Start display** |
| Presenter laptops (same Wi-Fi) | `https://<this-PC-IP>:8443/`, or scan the QR code on screen |

On first visit, each device shows a certificate warning because the certificate is self-signed. Choose **Advanced → Proceed**. Browsers only allow screen capture on HTTPS pages.

If Windows Firewall asks, allow Python on **Private networks**.

## Features
- 6-digit random passcode and a QR code on the room screen. By default the passcode changes after every session.
- Up to 4 presenters at once, with automatic single, split and quad layouts. "Show only this" or a double-click switches to one screen.
- Presenters can pause and resume, change which window they share, share audio, and choose a mode for sharp text or for smooth video.
- Host toolbar (move the mouse on the display): Lock room, New passcode, Fit/Fill, Pin join code, Fullscreen, Remove a presenter.
- Brute-force protection: 5 wrong passcodes from one IP within 60 s blocks that IP for 2 minutes.
- Video travels peer-to-peer over WebRTC, which is encrypted (DTLS-SRTP). The server only relays connection setup and never sees screen content.

## Options
```
python server.py --port 443               # cleaner URL (may need admin)
python server.py --public-host share.local:8443
python server.py --no-tls                 # only behind an HTTPS reverse proxy
```

## Limits
- Sharing works from desktop browsers: Chrome, Edge, Firefox, Safari. Mobile browsers (iOS, Android) cannot capture the screen, so phones need a native app or AirPlay/Miracast.
- Presenters and the display must be able to reach each other on the network. Guest Wi-Fi with "client isolation" blocks this. Sharing across networks would need a TURN server.
