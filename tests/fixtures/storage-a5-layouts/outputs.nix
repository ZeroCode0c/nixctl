{ pkgs, ... }:
{
  environment.systemPackages = with pkgs; [ openssl.dev zellij.foo ];
}
