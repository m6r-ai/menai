"""Main Menai (AI Functional Programming Language) class with enhanced error messages."""

from collections.abc import Iterator
import hashlib
from importlib.resources import files
from pathlib import Path
import os

from contextlib import contextmanager

from menai.bytecode.menai_bytecode import CodeObject
from menai.menai_compiler import MenaiCompiler
from menai.ast.menai_ast import MenaiASTNode
from menai.menai_value import MenaiDict, MenaiFunction, MenaiValue
from menai.vm.menai_vm import MenaiVM
from menai.menai_error import MenaiModuleNotFoundError, MenaiModuleError, MenaiCircularImportError


class Menai:
    """
    Menai (AI Functional Programming Language) calculator with LISP-like syntax and enhanced error messages.

    This version provides comprehensive error reporting with:
    - Clear explanations of what went wrong
    - Context showing the problematic input
    - Suggestions for how to fix the problem
    - Examples of correct usage
    - Position information where helpful

    Designed specifically to help LLMs understand and self-correct errors.

    Execution Model:
    - Uses bytecode ir_builder and VM for all evaluation
    - Tail-call optimized for recursive functions
    - High performance through bytecode compilation and optimized VM
    """

    def __init__(self, module_path: list[str] | None = None):
        """
        Initialize Menai calculator.

        Args:
            module_path: List of directories to search for modules (default: ["."])
        """
        self._module_path = module_path or ["."]

        # Module system state
        self.module_cache: dict[str, MenaiASTNode] = {}  # module_name -> dict
        self.module_hashes: dict[str, str] = {}  # module_name -> sha256 hex digest
        self.loading_stack: list[str] = []  # Track currently-loading modules for circular detection

        # Compiler and VM
        self.compiler = MenaiCompiler(module_loader=self)
        self.vm = MenaiVM()

    def compile(
        self,
        expression: str,
        inject: tuple[str, MenaiValue] | None = None,
    ) -> CodeObject:
        """
        Compile a Menai expression to bytecode without executing it.

        The returned CodeObject can be passed to `execute_raw` for
        execution without re-compilation, allowing the compilation cost to
        be separated from execution cost (useful for benchmarking).

        Args:
            expression: Menai expression string to compile
            inject: Optional (binding name, value) pair.  When given, the
                expression is wrapped in a single lexical binding of that name
                holding the value.

        Returns:
            Compiled bytecode ready for execution
        """
        return self.compiler.compile(expression, inject=inject)

    def execute_raw(self, code: CodeObject) -> 'MenaiValue':
        """
        Execute compiled bytecode and return the raw MenaiValue.

        Unlike `evaluate`, this does not convert the result to
        Python types via to_python(), avoiding the traversal overhead.

        Args:
            code: Compiled code object (from `compile`)

        Returns:
            The result as a raw MenaiValue
        """
        self.vm.clear_cancellation()
        return self.vm.execute(code)

    def load_artifact(self, data: bytes) -> CodeObject:
        """
        Decode a compiled artefact into a CodeObject.

        The artefact is the canonical encoding specified in docs/artefact_format.md.
        The result is an ordinary CodeObject and can be passed to `execute_raw`;
        it raises MenaiError when the bytes are not a well-formed artefact.
        """
        return self.vm.decode_artifact(data)

    def evaluate_raw(self, expression: str) -> 'MenaiValue':
        """
        Compile and evaluate a Menai expression, returning the raw MenaiValue.

        Args:
            expression: Menai expression string to evaluate

        Returns:
            The result of evaluating the expression as MenaiValue
        """
        self.vm.clear_cancellation()

        # Compile (lexing, parsing, semantic analysis, IR building, code generation)
        code = self.compiler.compile(expression)

        # Execute
        result = self.vm.execute(code)
        return result

    def evaluate(self, expression: str) -> int | float | str | bool | list | MenaiFunction:
        """
        Evaluate an Menai expression with comprehensive enhanced error reporting.

        Args:
            expression: Menai expression string to evaluate

        Returns:
            The result of evaluating the expression converted to Python types

        Raises:
            MenaiTokenError: If tokenization fails (with detailed context and suggestions)
            MenaiParseError: If parsing fails (with detailed context and suggestions)
            MenaiEvalError: If evaluation fails (with detailed context and suggestions)
        """
        result = self.evaluate_raw(expression)
        return result.to_python()

    def evaluate_and_format(self, expression: str) -> str:
        """
        Evaluate an Menai expression and return formatted result with comprehensive enhanced error reporting.

        Args:
            expression: Menai expression string to evaluate

        Returns:
            String representation of the result using LISP conventions

        Raises:
            MenaiTokenError: If tokenization fails (with detailed context and suggestions)
            MenaiParseError: If parsing fails (with detailed context and suggestions)
            MenaiEvalError: If evaluation fails (with detailed context and suggestions)
        """
        result = self.evaluate_raw(expression)
        return result.describe()

    def evaluate_raw_with_dict(
        self,
        expression: str,
        name: str,
        value: MenaiDict
    ) -> MenaiValue:
        """
        Evaluate a Menai expression with a single dict bound to a chosen name.

        The dict is spliced into the program as one lexical binding, one layer
        above the prelude and one layer below the expression, so the expression
        reads it by name and unpacks it with dict-get::

            (dict-get <name> "key")

        The name is chosen by the caller.  It must not begin with '$' (reserved
        for opcode-backed primitives) and must not be a prelude name.

        This is the primary engine entry point for the transform harness.  The
        caller reads file content, builds a MenaiDict of the values (e.g. a
        MenaiString for "input-text", a MenaiList of MenaiString for
        "input-lines"), then passes a Menai expression that transforms them.

        Args:
            expression: Menai source expression to compile and evaluate.
            name: The binding name the expression reads the dict by.
            value: The dict of inputs available to the expression.

        Returns:
            The raw MenaiValue result (caller inspects type and extracts value).
        """
        self.vm.clear_cancellation()
        code = self.compile(expression, inject=(name, value))
        return self.vm.execute(code)

    def evaluate_and_format_with_dict(
        self,
        expression: str,
        name: str,
        value: MenaiDict
    ) -> str:
        """
        Evaluate a Menai expression with a dict binding, returning a formatted string.

        Equivalent to evaluate_raw_with_dict but returns the Menai describe()
        string representation of the result, matching the format returned by
        evaluate_and_format.

        Args:
            expression: Menai source expression to compile and evaluate.
            name: The binding name the expression reads the dict by.
            value: The dict of inputs available to the expression.

        Returns:
            String representation of the result using Menai describe() conventions.
        """
        return self.evaluate_raw_with_dict(expression, name, value).describe()

    # Module System Implementation (MenaiASTModuleLoader interface)

    @contextmanager
    def begin_loading(self, module_name: str) -> Iterator[None]:
        """
        Begin loading a module with circular import detection.

        This context manager tracks the module in the loading stack and
        automatically cleans up when exiting (even on exception).

        Args:
            module_name: Name of module being loaded

        Yields:
            None

        Raises:
            MenaiCircularImportError: If this module is already being loaded
        """
        # Check for circular dependency BEFORE adding to stack
        if module_name in self.loading_stack:
            cycle = self.loading_stack + [module_name]
            raise MenaiCircularImportError(import_chain=cycle)

        # Add to loading stack
        self.loading_stack.append(module_name)
        try:
            yield

        finally:
            # Always remove from stack, even if loading fails
            self.loading_stack.pop()

    def _compute_file_hash(self, file_path: str) -> str:
        """
        Compute SHA256 hash of file content.

        Uses chunked reading for memory efficiency with large files.

        Args:
            file_path: Path to file to hash

        Returns:
            SHA256 hash as hex string
        """
        hasher = hashlib.sha256()
        with open(file_path, 'rb') as f:
            while chunk := f.read(8192):
                hasher.update(chunk)

        return hasher.hexdigest()

    def resolve_module(self, module_name: str) -> str:
        """
        Find module file in search path.

        Security: Module names must not use absolute or relative path navigation.
        Only simple names (e.g., "calendar") or subdirectory paths (e.g., "lib/validation")
        are allowed. This prevents escaping the configured module directories.

        Args:
            module_name: Name like "calendar" or "lib/validation"

        Returns:
            Full path to module file

        Raises:
            MenaiModuleNotFoundError: If module not found in search path
            MenaiModuleError: If module name contains invalid path components
        """
        # Reject absolute paths
        if module_name.startswith('/') or (os.sep != '/' and module_name.startswith(os.sep)):
            raise MenaiModuleError(
                message=f"Absolute module paths are not allowed: '{module_name}'",
                context="Module names must be relative to the module search path",
                suggestion="Use a simple module name like 'calendar' or 'lib/validation'"
            )

        # Reject relative path navigation (. or ..)
        if module_name.startswith('./') or module_name.startswith('../') or '/./' in module_name or '/../' in module_name:
            raise MenaiModuleError(
                message=f"Relative path navigation is not allowed in module names: '{module_name}'",
                context="Module names must not contain './' or '../' path components",
                suggestion="Use a simple module name like 'calendar' or 'lib/validation'"
            )

        # Search for module in configured paths
        for directory in self._module_path:
            module_path = Path(directory) / f"{module_name}.menai"
            if module_path.exists():
                return str(module_path)

        raise MenaiModuleNotFoundError(
            module_name=module_name,
            search_paths=self._module_path
        )

    def load_module(self, module_name: str) -> MenaiASTNode:
        """
        Load and compile a module to a fully resolved AST.

        This implements the MenaiASTModuleLoader interface. It compiles the module through
        the full front-end pipeline (lex, parse, semantic analysis, module resolution).
        The result is cached for subsequent imports. Cache is automatically invalidated
        when the module file content changes (detected via SHA256 hash).

        Note: Callers should use begin_loading() before calling this method to enable
        circular import detection. The module resolver handles this automatically.

        Args:
            module_name: Name of module to load

        Returns:
            Fully resolved AST of the module (all imports already resolved)

        Raises:
            MenaiModuleNotFoundError: If module file not found
            MenaiCircularImportError: If circular dependency detected (via begin_loading)
            MenaiError: If module compilation fails
        """
        # Resolve to file path
        try:
            module_path = self.resolve_module(module_name)

        except MenaiModuleNotFoundError:
            # File doesn't exist - clean up any stale cache entries
            self.module_cache.pop(module_name, None)
            self.module_hashes.pop(module_name, None)
            raise

        # Compute current file hash for cache invalidation
        try:
            current_hash = self._compute_file_hash(module_path)

        except OSError as e:
            # File disappeared after resolve - clean up cache and raise
            self.module_cache.pop(module_name, None)
            self.module_hashes.pop(module_name, None)
            raise MenaiModuleNotFoundError(
                module_name=module_name,
                search_paths=self._module_path
            ) from e

        # Check cache validity using content hash
        if module_name in self.module_cache:
            cached_hash = self.module_hashes.get(module_name)
            if cached_hash == current_hash:
                # Cache is valid - return cached AST
                return self.module_cache[module_name]

            # Cache is stale - will reload below

        # Load source code
        with open(module_path, 'r', encoding='utf-8') as f:
            code = f.read()

        # Compile through the front-end pipeline (lex, parse, analyze, resolve imports)
        # This will recursively handle any imports within this module.
        # The module resolver will call begin_loading() for each nested import,
        # which provides circular import detection.
        # Use module name with .menai extension for source_file (relative path).
        # A module's export form is preserved for the importer to consume.
        resolved_ast = self.compiler.compile_to_resolved_ast(
            code, f"{module_name}.menai", is_program=False
        )

        # Cache the resolved module and update hash after successful compilation
        self.module_cache[module_name] = resolved_ast
        self.module_hashes[module_name] = current_hash

        return resolved_ast

    def clear_module_cache(self) -> None:
        """Clear the module cache and hashes. Useful for development/testing."""
        self.module_cache.clear()
        self.module_hashes.clear()

    def invalidate_module(self, module_name: str) -> None:
        """
        Invalidate a specific module in the cache, forcing reload on next import.

        Args:
            module_name: Name of module to invalidate (e.g., "calendar" or "lib/validation")
        """
        self.module_cache.pop(module_name, None)
        self.module_hashes.pop(module_name, None)

    def reload_module(self, module_name: str) -> MenaiASTNode:
        """
        Force reload a module, bypassing cache.

        Args:
            module_name: Name of module to reload

        Returns:
            Fully resolved AST of the reloaded module
        """
        self.invalidate_module(module_name)
        return self.load_module(module_name)

    def set_module_path(self, module_path: list[str]) -> None:
        """
        Set the module search path and clear the module cache.

        This should be called when the base directory of the project changes, to
        ensure modules are loaded from the correct location and stale cached modules
        are discarded.

        Args:
            module_path: List of directories to search for modules
        """
        self._module_path = module_path

        # Clear the cache since modules from the old path are no longer valid
        self.clear_module_cache()

        # Also clear the loading stack to ensure clean state
        self.loading_stack.clear()

    def module_path(self) -> list[str]:
        """
        Get the current module search path.

        Returns:
            List of directories in the module search path
        """
        return self._module_path

    @staticmethod
    def stdlib_path() -> Path | None:
        """
        Return the on-disk directory containing the standard library modules.

        The standard library ships as package data inside the `menai` package
        and is located through `importlib.resources`.  When the package is
        installed unpacked (the normal case for a wheel) the resource directory
        is a real filesystem path and is returned here.  Returns None when there
        is no filesystem location, in which case `stdlib_source` is still
        usable.

        Returns:
            Path to the standard library directory, or None if there is none
        """
        resource = files("menai") / "stdlib"
        try:
            return Path(str(resource))

        except TypeError:
            return None

    @staticmethod
    def stdlib_source(module_name: str) -> str:
        """
        Return the source text of a standard library module.

        This is the primitive for reading the standard library: it works for
        every installation shape, including ones where the package is not
        unpacked to a real directory, because `importlib.resources` can read
        a resource without it corresponding to a file.

        Args:
            module_name: Standard library module name (e.g. "json-decode")

        Returns:
            The module's source text
        """
        return (files("menai") / "stdlib" / f"{module_name}.menai").read_text()

    @staticmethod
    def build_module_path(source_dir: str | None = None) -> list[str]:
        """
        Compose the default module search path from its layers.

        The path is composed in precedence order, highest first:

          1. Application library directories from the MENAI_PATH environment
             variable (a list separated by the platform path separator, like
             PATH)
          2. The directory of the source file being compiled, when given
          3. The standard library directory

        Resolution is first-match-wins in this order, so an application library
        may shadow a standard library module of the same name.  Empty MENAI_PATH
        segments are ignored, and duplicate directories are removed while
        preserving precedence.

        This is the composition the tools use when no explicit path is given.
        A caller that needs full control passes `module_path` to the
        constructor instead, which is used verbatim.

        Args:
            source_dir: Directory of the source file being compiled, or None

        Returns:
            The composed module search path
        """
        candidates: list[str] = []

        menai_path = os.environ.get("MENAI_PATH", "")
        for segment in menai_path.split(os.pathsep):
            if segment:
                candidates.append(segment)

        if source_dir is not None:
            candidates.append(source_dir)

        stdlib_dir = Menai.stdlib_path()
        if stdlib_dir is not None:
            candidates.append(str(stdlib_dir))

        module_path: list[str] = []
        for directory in candidates:
            if directory not in module_path:
                module_path.append(directory)

        return module_path
