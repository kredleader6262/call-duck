# Call Duck

Call Duck lowers other apps or pauses music during a Windows call. It restores volume and playback after the call ends.

Start with the [setup guide](SETUP.md) for Python 3.13, scheduled tasks, call detection, and the overlay. Optional features include [custom skins](skins/SKINS.md), Spotify track links, and a [spectrum stream](VISUALIZER.md).

Run the offline tests from PowerShell with the project environment.

```powershell
.\.venv\Scripts\python.exe -B -m unittest -v
```

Keep the Spotify and sharing JSON files local. They contain credentials. The repository also excludes logs, recovery state, and personal overlay settings.
