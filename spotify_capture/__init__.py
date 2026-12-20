"""Record the songs the Spotify desktop app plays on Linux, one tagged FLAC file per song.

How the modules fit together:

    cli          start-up: options, settings, lock, --reroute's question, crash recovery, the main loop
    session      follows what Spotify plays: when a song starts, pauses, ends, is cut off
    mpris        talks to the Spotify app over D-Bus (MPRIS)
    track        what Spotify says about a song, and the file name made from it
    recording    one song on the disk while it plays: WAV parts and pw-record
    pipewire     the PipeWire tools: Spotify's stream, volume, routing, pw-record
    outputs      --reroute: the PC's audio outputs, switching a sound card over and back
    wav          reading and repairing WAV headers, joining parts
    files        safe file operations: part files, finished files, paths in the log
    flac         turning finished songs into tagged FLAC files, in a helper process
    lengths      how much of a song got recorded, and the list of those not saved (captures/length-check.log)
    spotify_api  the Spotify Web API, for all artists (the app reports only the first)
    config       config.toml and credentials.toml
"""
