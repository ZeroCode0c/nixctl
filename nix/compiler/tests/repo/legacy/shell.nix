# Not a primitive yet: it still branches on the host (twice) and asks for it.
{ host, lib, ... }:
{ shell = if host == "desktop" then "zsh" else "bash"; } # host in a comment does not count
