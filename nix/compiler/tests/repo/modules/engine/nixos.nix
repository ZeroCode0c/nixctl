{ config, ... }: { out = "engine on, users: ${toString config.t.host.users}"; }
