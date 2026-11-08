Motorsport sessions that overrun are recorded to the end. ESPN lists a
session's start but not its end, so a Jellyfin recording stopped at the
assumed length even when red flags or rain kept the session going for hours.
While ESPN reports the session still in progress, the Formula 1 channel keeps
its stream window open, and a Jellyfin recording of the session that is about
to stop gets a follow-on recording, "F1 Qualifying (continued)", on the same
channel, starting a minute before it stops (Jellyfin cannot lengthen a running
recording). Follow-ons repeat in 30-minute blocks until ESPN reports the
session over, at most five hours after its start.
