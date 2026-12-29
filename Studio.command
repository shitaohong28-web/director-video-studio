#!/bin/sh
# Finder / Terminal launch. No shell profile edits, sudo, Gatekeeper exceptions or pip installs.
set -eu
umask 077
unset CDPATH PYTHONHOME PYTHONPATH TCL_LIBRARY TK_LIBRARY
export PATH=/usr/bin:/bin:/usr/sbin:/sbin
cd -P "$(dirname "$0")"
entry="$PWD/tools/studio_mac.py"
[ "$(/usr/bin/uname -s)" = Darwin ] || { echo "请在 Mac 上运行。Windows 请打开 Studio.cmd。" >&2; exit 2; }
[ -f "$entry" ] || { echo "请先完整解压项目，然后重新打开 Studio.command。" >&2; exit 2; }
mode="${1:-}"
case "$mode" in
  --demo|--check|--doctor|--self-test|--mac-smoke) probe='import sys; sys.exit(sys.version_info < (3,12))' ;;
  *) probe='import sys,tkinter; sys.exit(sys.version_info < (3,12))' ;;
esac

find_python() {
    for choice in "${DVS_MAC_PYTHON:-}" /Library/Frameworks/Python.framework/Versions/3.14/bin/python3 /Library/Frameworks/Python.framework/Versions/3.13/bin/python3 /Library/Frameworks/Python.framework/Versions/3.12/bin/python3 /Library/Frameworks/Python.framework/Versions/Current/bin/python3 /opt/homebrew/bin/python3 /usr/local/bin/python3; do
        case "$choice" in /*) ;; *) continue ;; esac
        if [ -x "$choice" ] && "$choice" -I -B -X utf8 -c "$probe" </dev/null >/dev/null 2>&1; then
            runtime="$choice"
            return 0
        fi
    done
    return 1
}

if ! find_python; then
    if [ -n "$mode" ]; then
        echo '需要 Python 3.12 或更高版本。图形窗口还需 Tk。请不带参数打开 Studio.command 配置。' >&2
        exit 3
    fi
    /usr/bin/osascript -e 'display dialog "工作室需要带 Tk 的 Python 3.12 或更高版本。下载 Python 官网的 3.14.11 通用安装包（约 72 MB），核对摘要和签名后打开系统安装器？需要你在安装器内确认。不会自动安装媒体工具或模型。" with title "Director · Mac 初次配置" buttons {"取消","下载并打开安装器"} default button 2 cancel button 1' >/dev/null || exit 0
    parent="$HOME/Library/Caches"
    /bin/mkdir -p "$parent"
    dest=$(/usr/bin/mktemp -d "$parent/DirectorSetup.XXXXXXXX")
    pkg="$dest/python-3.14.11-macos11.pkg"
    echo "正在下载 Python 官方通用安装包。文件保存在 $dest"
    url='https://www.python.org/ftp/python/3.14.11/python-3.14.11-macos11.pkg'
    digest='ce89b7aaf6567e80fb08ff2e99626c5779ebf40cba81bcae477060a4b7eefbf9'
    if ! /usr/bin/curl -q --fail --location --proto '=https' --proto-redir '=https' --connect-timeout 20 --max-time 900 --retry 2 --output "$pkg" "$url" ||
       [ "$(/usr/bin/shasum -a 256 "$pkg" | /usr/bin/cut -d ' ' -f 1)" != "$digest" ] ||
       ! /usr/sbin/pkgutil --check-signature "$pkg"; then
        echo '下载或校验未通过，已停止。也可以从 python.org 下载带 Tk 的 Mac 官方安装包。' >&2
        exit 4
    fi
    /usr/bin/open "$pkg"
    /usr/bin/osascript -e 'display dialog "请先完成系统安装器中的 Python 安装。完成后点“继续”打开工作室。" with title "Director · Mac 初次配置" buttons {"稍后","继续"} default button 2 cancel button 1' >/dev/null || exit 0
    find_python || { echo "未找到带 Tk 的 Python。安装后可再次打开工作室。" >&2; exit 3; }
fi
exec "$runtime" -I -B -X utf8 "$entry" "$@"
