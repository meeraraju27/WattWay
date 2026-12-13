# WattWay

Highway EV charger reservation and café pre-order.

## Run it in VS Code

1. Install Python 3.10 or newer from python.org. On Windows, tick "Add python.exe to PATH".
2. In VS Code choose File > Open Folder and pick the `WattWay` folder (unzip it first).
3. Choose Terminal > New Terminal and type:
   - Windows: `python server.py`
   - Mac: `python3 server.py`
4. The app opens at http://localhost:8050. Press Ctrl+C in the terminal to stop it.

There is nothing else to install.

## Sign in

| Who | Username | Password |
|---|---|---|
| Driver | sreeraj | sreerajshaji |
| Driver | rahul | rahulraj |
| Staff, Metro Station | meera | meeraraju |
| Staff, LuLu Mall | anjali | anjalinair |

To show driver and staff together, use a normal window for one and a private window for the other.

## Show it in 2 minutes

1. As sreeraj, reserve Metro Station bay A1, then press "Plug in and start".
2. On the Café tab, order a coffee and a dosa.
3. As meera, press "Ready" on that order.
4. As sreeraj, open "My charge" and wait for 80% (about 15 seconds; one second counts as one minute). Stop and pay.
5. As sreeraj, reserve a bay "in 30 minutes". As meera, press "Report fault" on it. The booking moves to another bay.

The data resets every time you start it.
