# A user logged into sway runs pcbnew with the API switched on the way the Home
# Manager module does it, and an MCP client drives the installed kicad-mcp over
# stdio: real socket discovery, live reads, an edit and undo, and a window grab.
{ pkgs, nixosModule, scripts }:
let
  demos = "${pkgs.kicad.base}/share/kicad/demos";
  client = pkgs.python3.withPackages (p: [ p.mcp ]);

  swayConfig = pkgs.writeText "sway-config" ''
    default_border none
    output * bg #202020 solid_color
  '';

  # A fresh config shows the first-run wizard and prompts unless these are present.
  setup = pkgs.writeShellScript "kicad-setup" ''
    set -eu
    cp -r ${demos}/pic_programmer ~/pic && chmod -R u+w ~/pic
    cfg=~/.config/kicad/10.0
    mkdir -p $cfg
    echo '{"do_not_show_again":{"data_collection_prompt":true,"update_check_prompt":true}}' \
      >$cfg/kicad_common.json
    for t in sym fp design_block; do
      printf '(%s_lib_table\n  (version 7)\n)\n' $t >$cfg/$(echo $t | tr _ -)-lib-table
    done
    ${pkgs.lib.getExe scripts.enableApi} $cfg/kicad_common.json
  '';
in
pkgs.testers.runNixOSTest {
  name = "kicad-mcp-live";

  nodes.machine = { pkgs, ... }: {
    imports = [ nixosModule ];
    programs.kicad-mcp.enable = true;
    programs.sway.enable = true;
    environment.systemPackages = [ pkgs.kicad pkgs.grim ];
    environment.variables = {
      WLR_RENDERER = "pixman";
      WLR_NO_HARDWARE_CURSORS = "1";
    };
    users.users.alice = { isNormalUser = true; uid = 1000; };
    services.getty.autologinUser = "alice";
    environment.loginShellInit = ''
      [ "$(tty)" = /dev/tty1 ] && exec sway --config ${swayConfig}
    '';
    virtualisation = {
      memorySize = 4096;
      cores = 4;
      qemu.options = [ "-vga none" "-device virtio-gpu-pci" ];
    };
  };

  testScript = ''
    import shlex

    def user(cmd, **kw):
        env = ("export XDG_RUNTIME_DIR=/run/user/1000;"
               " export SWAYSOCK=$(echo /run/user/1000/sway-ipc.*.sock);"
               " export WAYLAND_DISPLAY=$(cd /run/user/1000 && ls wayland-* | grep -v lock | head -1);")
        return f"su - alice -c {shlex.quote(env + cmd)}"

    start_all()
    machine.wait_until_succeeds("ls /run/user/1000/sway-ipc.*.sock", timeout=180)
    machine.succeed(user("${setup}"))
    machine.succeed(user("swaymsg exec 'pcbnew ~/pic/pic_programmer.kicad_pcb'"))
    try:
        machine.wait_until_succeeds("test -S /tmp/kicad/api.sock", timeout=240)
        machine.wait_until_succeeds(user("swaymsg -t get_tree | grep -q 'PCB Editor'"), timeout=120)
    finally:
        machine.screenshot("pcbnew")
    print(machine.succeed(user(
        "${client}/bin/python ${../tests/vm/mcp_client.py} ~/pic/pic_programmer.kicad_pcb 2>&1")))
  '';
}
