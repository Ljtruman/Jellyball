DaddyLive plays again after its player started encrypting the segment
addresses in its playlists: the key comes with the playlist token, so Jellyball
keeps it alongside the token, opens the playlist the way the player does, and
renews both together. Segments packed behind a `TIKTIKTSGZ` marker, or in RGBA
images, are unpacked too.
