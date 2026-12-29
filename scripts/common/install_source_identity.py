"""固定 Git 来源、核验控制材料，并按安装布局投影 wheel 与角色源码身份。"""

import ast
import hashlib
import os
import shutil
import stat
import subprocess
from collections.abc import Callable, Mapping
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory

from scripts.common.source_archive import is_source_archive, verify_source_archive
from scripts.common.stable_file_input import StableFileReader, consume_stable_regular_file

# 仅此受管 npm 依赖树不属于安装器的 Python 源码面；依赖根仍须通过原目录信任检查。


def git_source_environment(repository_root: Path, environment: Mapping[str, str]) -> dict[str, str]:
    """固定请求检出的控制目录、工作树及原始对象，排除调用环境的 Git 重定向。

    用户和仓库配置仍用于换行与 clean filter；身份核验不采用 fsmonitor 缓存或替换引用。
    """
    root = repository_root.resolve()
    return {
        **{name: value for name, value in environment.items() if not name.upper().startswith("GIT_")},
        "GIT_DIR": str(root / ".git"),
        "GIT_WORK_TREE": str(root),
        "GIT_NO_REPLACE_OBJECTS": "1",
        "GIT_NO_LAZY_FETCH": "1",
        "GIT_OPTIONAL_LOCKS": "0",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_KEY_0": "core.fsmonitor",
        "GIT_CONFIG_VALUE_0": "false",
    }


def tracked_git_source_identity(repository_root: Path, *, git_executable: str = "git") -> dict[str, str | bool]:
    """记录固定检出的提交与已跟踪差异，允许初始工作树含未提交修改。

    隐藏索引位在临时副本中解除，保留用户的 staged 状态和真实索引。差异由 Git 按自身的
    attributes、换行、过滤器和文件模式语义计算，原始字节摘要用于前后源码比较。
    """
    root = repository_root.resolve()
    if is_source_archive(root):
        archived = verify_source_archive(root)
        return {"commit": archived.commit, "tracked_worktree_clean": True,
                "tracked_diff_digest": hashlib.sha256(b"").hexdigest()}
    environment = git_source_environment(root, os.environ)

    def read_git(*arguments: str, input_bytes: bytes | None = None) -> bytes:
        """只执行本次身份采样的 Git 命令，路径输入保持 NUL 分隔。"""
        return subprocess.run(
            (git_executable, "-C", str(root), *arguments), env=environment,
            input=input_bytes, capture_output=True, check=True,
        ).stdout

    entries = read_git("ls-files", "-v", "-z", "--").split(b"\x00")
    assumed = [entry[2:] for entry in entries if entry[:1].islower()]
    skipped = [entry[2:] for entry in entries if entry[:1] in {b"S", b"s"}]

    def identity() -> dict[str, str | bool]:
        """从当前选定索引读取工作树状态和相对固定提交的完整差异。"""
        status = read_git(
            "status", "--porcelain=v2", "--branch", "--no-ahead-behind", "--untracked-files=no", "-z", "--",
        ).split(b"\x00")
        prefix = b"# branch.oid "
        commit = next((row[len(prefix):].decode("ascii") for row in status if row.startswith(prefix)), "")
        if len(commit) != 40 or any(character not in "0123456789abcdef" for character in commit):
            raise ValueError("validation_source_commit_invalid")
        changed = any(row and not row.startswith(b"# ") for row in status)
        difference = read_git("diff", "--no-ext-diff", "--no-textconv", "--binary", commit, "--") if changed else b""
        return {
            "commit": commit,
            "tracked_worktree_clean": not changed,
            "tracked_diff_digest": hashlib.sha256(difference).hexdigest(),
        }

    if not assumed and not skipped:
        return identity()
    index = Path(os.fsdecode(read_git("rev-parse", "--path-format=absolute", "--git-path", "index")
                             .removesuffix(b"\n")))
    with TemporaryDirectory(prefix="validation-source-index-") as directory:
        private_index = Path(directory) / "index"
        shutil.copyfile(index, private_index)
        environment["GIT_INDEX_FILE"] = str(private_index)
        for option, paths in (("--no-assume-unchanged", assumed), ("--no-skip-worktree", skipped)):
            if paths:
                read_git(
                    "-c", "core.splitIndex=false", "update-index", "--no-split-index", option, "-z", "--stdin",
                    input_bytes=b"\x00".join(paths) + b"\x00",
                )
        return identity()


def verify_git_source_metadata(
    repository_root: Path,
    *,
    require_trusted_path: Callable[[Path], None],
    read_git: Callable[[tuple[str, ...]], str],
    require_local_directory: bool = False,
) -> None:
    """在 status 等可执行过滤器的命令前核验 Git 控制输入，并绑定实际工作树。

    路径所有权由调用方的宿主策略验证；本函数拒绝符号链接和特殊文件，沿 gitdir、commondir、对象库
    alternates 及 include/includeIf 检查实际引用。条件 include 的引用也须受信，避免条件变化后
    加载另一权限域。缺失 include 可保留，但其最近现存父目录须受信。

    ``read_git`` 复用调用方的隔离执行器及时间、输出约束，须禁用系统及用户全局配置；这里只调用不执行
    hooks 或过滤器的 config、rev-parse。安装 bootstrap 可要求本地 .git 目录，部署快照允许
    由受信 gitfile 指定的 linked worktree。不缓存跨操作的权限结论。
    """

    visited: set[Path] = set()
    configurations: set[Path] = set()

    def trusted(path: Path) -> os.stat_result:
        """核验规范路径的实际类型，再消费调用方的文件和父链权限策略。"""
        metadata = path.lstat()
        if path.resolve(strict=True) != path or not (stat.S_ISDIR(metadata.st_mode) or stat.S_ISREG(metadata.st_mode)):
            raise ValueError("git_source_metadata_invalid")
        require_trusted_path(path)
        return metadata

    def text_file(path: Path) -> str:
        """稳定读取 Git 路径指针；普通配置正文仍由 Git 自身解析。"""
        if not stat.S_ISREG(trusted(path).st_mode):
            raise ValueError("git_source_metadata_invalid")
        return consume_stable_regular_file(
            path, max_bytes=16 * 1024 * 1024, allow_empty=True,
            consumer=StableFileReader.read_all,
        ).decode("utf-8")

    def relative_to(directory: Path, value: str) -> Path:
        """按 Git 声明文件的目录解释路径，不跟随符号链接。"""
        if not value or "\x00" in value:
            raise ValueError("git_source_metadata_invalid")
        raw_path = directory / value
        path = Path(raw_path.anchor)
        for component in raw_path.parts[1:]:
            if component == "..":
                path = path.parent
            else:
                path /= component
                if path.is_symlink():
                    raise ValueError("git_source_metadata_invalid")
        return path

    def tree(root: Path) -> None:
        """同次检查只遍历一次重叠元数据目录；不读取对象正文。"""
        pending = [root]
        while pending:
            path = pending.pop()
            if path in visited:
                continue
            metadata = trusted(path)
            visited.add(path)
            if stat.S_ISDIR(metadata.st_mode):
                with os.scandir(path) as children:
                    pending.extend(Path(child.path) for child in children)

    def present(path: Path) -> bool:
        """缺失引用仍须固定可信父目录，避免稍后从另一权限域引入控制文件。"""
        if os.path.lexists(path):
            return True
        parent = path.parent
        while not os.path.lexists(parent):
            parent = parent.parent
        if not stat.S_ISDIR(trusted(parent).st_mode):
            raise ValueError("git_source_metadata_invalid")
        return False

    git_entry = repository_root / ".git"
    entry_metadata = trusted(git_entry)
    if stat.S_ISDIR(entry_metadata.st_mode):
        git_directory = git_entry
    elif require_local_directory:
        raise ValueError("git_source_directory_required")
    else:
        pointer = text_file(git_entry).rstrip("\r\n")
        if not pointer.startswith("gitdir: "):
            raise ValueError("git_source_metadata_invalid")
        git_directory = relative_to(repository_root, pointer.removeprefix("gitdir: "))
    if not stat.S_ISDIR(trusted(git_directory).st_mode):
        raise ValueError("git_source_metadata_invalid")
    common_pointer = git_directory / "commondir"
    common_directory = (
        relative_to(git_directory, text_file(common_pointer).rstrip("\r\n"))
        if os.path.lexists(common_pointer) else git_directory
    )
    if not stat.S_ISDIR(trusted(common_directory).st_mode):
        raise ValueError("git_source_metadata_invalid")
    for directory in sorted({git_directory, common_directory}, key=lambda path: len(path.parts)):
        tree(directory)

    object_directories = [common_directory / "objects"]
    inspected_objects: set[Path] = set()
    while object_directories:
        objects = object_directories.pop()
        if objects in inspected_objects or not present(objects):
            continue
        inspected_objects.add(objects)
        if not stat.S_ISDIR(trusted(objects).st_mode):
            raise ValueError("git_source_metadata_invalid")
        tree(objects)
        alternates = objects / "info/alternates"
        if os.path.lexists(alternates):
            # Git 只以 LF 分隔记录；普通路径内的 CR 和其他空白属于路径本身。
            for line in text_file(alternates).split("\n"):
                if not line or line.startswith("#"):
                    continue
                if line.startswith('"'):
                    # Git 用 C 字符串保护换行和非 ASCII 路径；只解释字节字面量，不求值代码。
                    try:
                        value = ast.literal_eval("b" + line.encode("utf-8").decode("ascii", "backslashreplace"))
                    except (SyntaxError, ValueError) as error:
                        raise ValueError("git_source_metadata_invalid") from error
                    if not isinstance(value, bytes):
                        raise ValueError("git_source_metadata_invalid")
                    line = os.fsdecode(value)
                object_directories.append(relative_to(objects, line))

    def configuration(path: Path) -> None:
        """先核文件再由 Git 解析本文件，递归信任所有配置引用后才启用 include。"""
        if path in configurations:
            return
        configurations.add(path)
        if not present(path):
            return
        if not stat.S_ISREG(trusted(path).st_mode):
            raise ValueError("git_source_metadata_invalid")
        prefix = ("config", "--file", str(path), "--no-includes", "--null")
        keys = set(read_git((*prefix, "--name-only", "--list")).split("\x00"))
        for key in sorted(keys):
            if key == "include.path" or key.startswith("includeif.") and key.endswith(".path"):
                values = read_git((*prefix, "--path", "--get-all", key))
                if not values.endswith("\x00"):
                    raise ValueError("git_source_metadata_invalid")
                for value in values[:-1].split("\x00"):
                    configuration(relative_to(path.parent, value))

    configuration(common_directory / "config")
    configuration(git_directory / "config.worktree")
    toplevel = read_git(("rev-parse", "--show-toplevel")).removesuffix("\n").removesuffix("\r")
    if Path(toplevel) != repository_root:
        raise ValueError("git_source_worktree_mismatch")


def git_hidden_entries_match_commit(
    repository_root: Path,
    commit: str,
    *,
    read_git: Callable[[tuple[str, ...]], str],
    exclusions: tuple[str, ...] = (),
) -> bool:
    """补查 status 跳过的索引条目，不改写 index，也不把标志本身视为源码漂移。

    assume-unchanged 和 skip-worktree 只决定哪些路径须复核；预期对象来自固定 commit。
    普通文件沿用 Git attributes 的换行及 clean filter 语义，链接比较链接文字。此处不要求
    root 所有权或单链接；特权调用方须先核验源码和 Git 控制材料，再允许执行过滤器。
    exclusions 与调用方的 status 使用同一 pathspec，排除项不参与内容比较。
    """
    hidden = {
        entry[2:] for entry in read_git(("ls-files", "-v", "-z", "--", ".", *exclusions)).split("\x00")
        if entry and (entry[0] == "S" or entry[0].islower())
    }
    if not hidden:
        return True
    committed: dict[str, tuple[str, str]] = {}
    for entry in read_git(("ls-tree", "-r", "-z", "--full-tree", commit)).split("\x00"):
        if entry:
            entry_metadata, relative = entry.split("\t", 1)
            mode, kind, digest = entry_metadata.split()
            if relative in hidden and kind == "blob":
                committed[relative] = (mode, digest)
    for relative in sorted(hidden):
        expected = committed.get(relative)
        if expected is None:
            return False
        mode, digest = expected
        path = repository_root / relative
        try:
            metadata = path.lstat()
            if mode == "120000" and stat.S_ISLNK(metadata.st_mode):
                target = os.fsencode(os.readlink(path))
                actual = hashlib.new(
                    "sha256" if len(digest) == 64 else "sha1",
                    f"blob {len(target)}\0".encode("ascii") + target,
                    usedforsecurity=False,
                ).hexdigest()
            elif stat.S_ISREG(metadata.st_mode):
                if mode == "120000":
                    symlinks = read_git(("config", "--type=bool", "--default=true", "--get", "core.symlinks"))
                    if symlinks.strip() != "false":
                        return False
                    # core.symlinks=false 时，Git 以不经过文本转换的普通文件保存链接文字。
                    conversion = "--no-filters"
                else:
                    if (bool(metadata.st_mode & stat.S_IXUSR) != (mode == "100755")
                            and read_git(("config", "--type=bool", "--default=true", "--get", "core.filemode"))
                            .strip() == "true"):
                        return False
                    conversion = f"--path={relative}"
                actual = read_git(("hash-object", conversion, "--", str(path))).strip()
            else:
                return False
        except OSError:
            return False
        if actual != digest:
            return False
    return True


def wheel_source_git_exclusions(declarations: object) -> tuple[str, ...]:
    """只排除声明的 wheel 包本身，不能把共用父目录中的角色源码一起隐藏。

    bootstrap 尚未允许导入核心时只做路径投影；完整布局合同仍由布局解析器校验。
    两个安装阶段消费同一函数，literal/top 规则不会把目录名解释为 Git 通配符。
    """
    if not isinstance(declarations, list):
        raise ValueError("installation_source_layout_invalid")
    wheel_paths: set[str] = set()
    role_paths: set[str] = set()
    for declaration in declarations:
        if not isinstance(declaration, dict):
            raise ValueError("installation_source_layout_invalid")
        source, distribution = declaration.get("source_path"), declaration.get("distribution")
        if not isinstance(source, str) or not isinstance(distribution, str):
            raise ValueError("installation_source_layout_invalid")
        path = PurePosixPath(source)
        if (not path.parts or path.is_absolute() or ".." in path.parts or path.as_posix() != source
                or "\\" in source or any(ord(character) < 32 for character in source)):
            raise ValueError("installation_source_layout_invalid")
        (wheel_paths if distribution == "wheel" else role_paths).add(source)
    # 不允许 wheel 排除规则吞掉嵌入它内部的活动角色，即使后续完整解析尚未执行。
    if any(role.casefold() == wheel.casefold() or role.casefold().startswith(wheel.casefold() + "/")
           for role in role_paths for wheel in wheel_paths):
        raise ValueError("installation_source_layout_overlaps_roles")
    return tuple(":(top,literal,exclude)" + source for source in sorted(wheel_paths))
