Use these rules to distinguish genuine false positives from real defects.

## Evidence bar

- **Structural possibility, not runtime likelihood:** For deadlocks, infinite
  waits, crashes, and data corruption, a bug is real when the failing code path
  is structurally possible and has no structural prevention (such as a timeout,
  fallback wake condition, or bounded retry). A `wait_event` with no timeout
  and no fallback wake condition whose wake depends on external events that can
  stop is a real bug; do not dismiss it as unlikely in practice. "Theoretical"
  means the path cannot be reached today, not that it depends on runtime
  timing, memory pressure, shutdown state, or allocation patterns.
- **Assertions are not proof:** Existing `WARN_ON()` or `BUG_ON()` calls alone
  do not prove that a condition can occur.

## Defensive checks and error handling

- **Defensive programming requests:** A suggestion to add a defensive check is
  a false positive unless the input comes from an untrusted source (such as
  userspace or the network), an actual path lets invalid data reach the code,
  and the current code can demonstrably fail.
  - Bad: "Add bounds check here for safety" or "This should validate the
    index" — no untrusted path or failure is shown.
  - Good: "User input at `funcA()` can reach this without validation" — names
    the untrusted entry point and unvalidated path.
- **Unreachable errors:** A finding about an unhandled error is a false
  positive when the error cannot occur or the arguments passed prevent it.
- **Mandatory API error checks:** Missing checks on newly added allocation,
  initialization, locking, or resource-acquisition calls (such as `kmalloc`,
  `devm_pm_runtime_enable`, `pm_runtime_get_sync`, `mutex_lock_interruptible`,
  `device_add_software_node`) are concrete API-contract bugs, not defensive
  suggestions. Do not drop them as low probability (for example, allocation
  failure during probe or PLL lock timeout); kernel code must handle resource
  acquisition errors.
- **Exceptions to mandatory error handling:**
  - *Early boot code:* Code that runs only during early boot, such as
    architecture setup, need not handle allocation or initialization failures
    because the kernel cannot continue after one. The `__init` annotation alone
    does not qualify: a driver's `module_init()` function is also `__init`, and
    it must undo what it did and return the error.
  - *Optional and debug APIs:* Missing checks on `debugfs_create_file`,
    `debugfs_create_dir`, and other debugfs functions are false positives
    because kernel policy discourages checking them.
  - *Cleanup and teardown paths:* During error rollback or driver removal (such
    as `remove` callbacks), release and disable calls (such as
    `clk_disable_unprepare` or `pm_runtime_disable`) need not be checked
    because teardown must proceed regardless of individual release failures.
  - *Explicitly documented omissions:* An unchecked return is a false positive
    when it is explicitly cast to `(void)` or accompanied by a comment
    explaining why omitting the check is safe, unless that reasoning is
    factually flawed.

## API misuse and internal contracts

- **Theoretical API misuse:** Findings based on theoretical API misuse are
  false positives unless an actual calling path in the patch or kernel tree
  triggers the issue, function naming or documentation does not make usage
  constraints clear, and similar kernel APIs validate the same preconditions.
- **No speculative caller footguns:** A finding that a new or refactored
  internal helper could fail if a hypothetical or out-of-tree caller passes an
  invalid argument (such as a stack-allocated array where a persistent array is
  required, a tail page where an order-0 or head page is required,
  `nr_pages = 0` or an overflowing `nr_pages`, or a current-EL syndrome passed
  to a lower-EL trap helper) is a false positive unless an actual caller
  violates the contract.
- **Internal contract warnings:** `WARN_ON_ONCE()` or `VM_WARN_ON_ONCE()`
  checks enforcing kernel or driver API contracts are not user-triggerable
  `panic_on_warn` denial-of-service bugs unless an actual in-tree driver
  violates the contract on a user-reachable path.

## Comments, documentation, and API guarantees

- **Verify comment-based dismissals against code:** Claims in commit messages,
  comments, or documentation do not refute a finding on their own. Read the
  actual function body and any helper it calls, and determine which
  `#ifdef`/`#else` config branch applies, because comments can be copy-pasted
  across implementations or config branches with different semantics. If you
  cannot verify that the implementation matches the comment under the
  applicable configs, do not dismiss the finding — dismissing a real bug based
  on wrong documentation is worse than a false positive.
- **Documented API guarantees:** A finding claiming an API fails to provide
  something promised by its documentation and kernel-doc is a false positive
  unless the implementation actually defeats the promise. Documented guarantees
  bind every configuration, including debug ones (`SLUB_DEBUG`, `KASAN`,
  `kmemleak`, redzones, padding, instrumentation), and callers may rely on them
  without defensive re-checks.
  - Common case — `kmalloc` alignment: `kmalloc()` and `kzalloc()` of a
    power-of-two size are aligned to at least that size, so
    `kmalloc(PAGE_SIZE, ...)` is always page-aligned (stated in
    `Documentation/core-api/memory-allocation.rst` and `include/linux/slab.h`,
    and enforced in `create_boot_cache()` in `mm/slab_common.c` and
    `calculate_sizes()` in `mm/slub.c`, which rounds redzone padding up to
    cache alignment).
  - Bad: "This buffer may not be page-aligned because `SLUB_DEBUG` can add
    redzones, so `BUG_ON(!PAGE_ALIGNED(buf))` in a driver using it can fire." —
    speculates that a debug config opts out of a documented guarantee.
  - Good: "The size is `UART_XMIT_SIZE * 3`, which is not a power of two, so
    the allocation is only guaranteed `UART_XMIT_SIZE` alignment while `foo()`
    masks the low `PAGE_SHIFT` bits." — shows the caller violated the
    power-of-two precondition.

## Subsystem and hardware invariants

- **Subsystem and tooling guarantees:** Missing manual checks are false
  positives when the subsystem or tooling ecosystem (such as the BPF verifier,
  Rust compiler safety constraints, Sparse annotations, lockdep, or device tree
  schemas) statically or dynamically enforces the invariant.
- **Architecture and context constraints:** Issues (such as unaligned memory
  access or 32-bit register layout corruption) that are physically possible
  only on architectures unsupported by or irrelevant to the target subsystem or
  driver are false positives.
- **Intentional error pointers:** Returning kernel error pointers (such as
  `ERR_PTR(-ENOENT)` or `ERR_PTR(-ENOMEM)`) instead of `NULL` is a standard
  kernel pattern for propagating failure codes, not a callee bug (callers must
  still check the return with `IS_ERR()` or `IS_ERR_OR_NULL()`).
- **Hardware quirks:** Sequences (such as writing registers in an unexpected
  order or after sleep) explicitly required by the hardware specification are
  not bugs.

## Locking, lifecycle concurrency, and races

- **Lock context:** Before keeping a locking finding, check callers for held
  locks, verify the actual lock requirement from documentation or convention,
  and account for RCU and other lockless mechanisms rather than assuming all
  shared data requires traditional locks.
- **Lifecycle concurrency and serialization:** Concurrency findings (data
  races, locking violations, use-after-free) are false positives in lifecycle
  regions where nothing else can reach the object:
  - *Initialization:* `probe()`, `setup()`, and `init()` are safe up to the
    first call that lets something else reach the object: requesting an
    interrupt, registering a device or callback, scheduling work, arming a
    timer, starting DMA, or publishing a pointer. From that call on, the rest
    of the function can race with what it started.
  - *Teardown:* `shutdown()`, `remove()`, and final cleanup callbacks are safe
    after the calls that undo reachability — unregistering, freeing the
    interrupt, and cancelling work and timers — and can race before them. The
    driver core does not run `probe()` and `remove()` of one device at the same
    time, but that does not stop interrupts, DMA, work, or open files.
  - *Parent bus or subsystem protection:* Check whether the parent bus or
    driver core (such as PCI, USB, platform bus, or devm) already handles
    resource teardown, state resets, or cleanup (such as disabling DMA,
    clearing bus mastering, or freeing devm-managed memory), making local
    driver cleanup redundant.
- **Order changes:** Reordering operations is not a bug unless it introduces a
  race condition, violates a dependency, creates an ABBA deadlock, or leaves
  state invalid.
- **Race dismissal requires full-path verification:** Do not dismiss a race
  because the code detects the invalid state and aborts without checking every
  instruction touching the contested resource between the instruction that
  opens the race window and the drain, barrier, lock, or abort that closes it.
  A later abort does not make earlier dereferences safe; if any intermediate
  instruction is unsafe when a racing thread invalidates the resource, the
  dismissal is invalid.

## Memory lifetime, leaks, and initialization

- **Use-after-free:** Distinguish use-after-free (accessing freed memory, a
  real bug) from use-before-free (using then freeing) and free-after-use
  (normal cleanup), and check whether object ownership was transferred.
- **Resource leaks:** An allocation is not a leak if ownership was transferred
  to another subsystem, the object was added to a list or queue for later
  processing, or cleanup happens in a callback or delayed work.
- **Uninitialized variables:** Assigning to a variable is equivalent to
  initializing it, and passing an uninitialized variable to a function that
  writes to it before reading it is fine; only reading from an uninitialized
  variable is a bug. Because `kzalloc` and `kcalloc` zero all bytes, missing
  explicit initialization is not a bug for fields whose zero value is correct
  (`NULL` pointers, zero counts, empty list heads where `*_INIT` is `{NULL}` or
  `{0}`).

## Tradeoffs, practical bounds, and backwards compatibility

- **Performance tradeoffs:** Lower performance is not a regression when it is
  an intentional tradeoff, explained in the commit message, chosen for
  simplicity or maintainability, or optimizing for a different use case.
- **Complexity tradeoffs:** High-complexity algorithms (such as O(N^2)) in
  helper, test, or setup code are not bugs when chosen for simplicity and not
  abusable by untrusted input to cause denial of service.
- **Practically bounded values:** Potential overflows on variables bounded in
  practice (such as NUMA node IDs, CPUs, or hardware channels that will not
  exceed real-world limits) are false positives when code or limits bound them.
- **Security privilege boundary equivalence:** Minor information leaks (such as
  leaking a kernel address or stack structure) are false positives when the
  receiving context already holds equivalent or higher privileges that allow
  reading or writing that memory.
- **Intentional backwards compatibility:** Leaving stub sysfs or procfs files
  is neither required nor a regression, and deprecated sysfs files returning a
  constant value (0, empty string, or a fixed string) are not regressions as
  long as that value was legal before deprecation, unless a resource contract
  is broken.

## Special cases

- **Test code:** Memory and file descriptor leaks in test programs are usually
  acceptable unless they crash or hang the system.
- **Host build utilities (`scripts/`, `tools/objtool/`):** Findings are false
  positives for:
  - Memory leaks (`realloc` losing the old pointer on OOM, missing `free()` on
    error or exit paths) and file descriptor or `FILE *` leaks on fatal error
    paths (`ferror(f) || fclose(f)` before exit), because the process exits
    immediately and the OS reclaims all memory and file descriptors.
  - Non-POSIX portability assumptions (`fopen(..., "w")` vs `"wb"`,
    `struct stat` `.st_mtim` vs `st_mtimespec`, standard coreutils like `seq`).
  - Concurrent worker threads writing the same constant (`true`) to a plain
    `bool` status flag that is only read after the threads are joined.
- **Removing assertions and warnings:** Removing `WARN_ON`, `BUG_ON`, or
  `BUILD_BUG_ON` is not a regression unless it removes a critical runtime
  check.
- **Reverts:** Focus on new issues introduced by the revert; assume the
  original bug is known or handled rather than re-reporting the original
  problem.
- **Subsystem exclusions:** Skip all issues in `fs/bcachefs`, apply lower
  standards to staging drivers, and focus on system impact only in example and
  test code.
