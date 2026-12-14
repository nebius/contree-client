# Go client guide

The `contree` package implements the Contree v1 API with `net/http`. It requires
Go 1.27 or later. CI tests Go 1.27.

Examples wrap errors with `fmt.Errorf("context: %w", err)`. Import `fmt` in the
enclosing Go file. Wrapped errors remain available through `errors.Is` and
`errors.As`.

## Install

```shell
go get github.com/nebius/contree-client/go/v1
```

## Construct a client

Pass production credentials explicitly:

```go
client, err := contree.NewClient(
    token,
    contree.WithProject(project),
)
if err != nil {
    return fmt.Errorf("create client: %w", err)
}
```

For local development, resolve the active saved profile and construct the
client:

```go
profile, err := contree.ResolveProfile("")
if err != nil {
    return fmt.Errorf("resolve active profile: %w", err)
}
client, err := contree.NewClientFromProfile(profile)
if err != nil {
    return fmt.Errorf("create client from profile: %w", err)
}
```

Pass an explicit profile name and `auth.ini` path when required:

```go
profile, err := contree.ResolveProfile("staging", "/run/secrets/contree/auth.ini")
if err != nil {
    return fmt.Errorf("resolve staging profile: %w", err)
}
```

`LoadProfiles` reads sibling `cli.ini` first and `auth.ini` second. Values from
`auth.ini` override conflicts. Every `[profile:NAME]` section inherits
`[DEFAULT]` values.

The default configuration directory uses this order:

1. `$CONTREE_HOME`
2. `$XDG_CONFIG_HOME/contree`
3. `~/.config/contree`

Profile selection uses an explicit name, then `$CONTREE_PROFILE`, then the
active `[DEFAULT] profile`. IAM profiles use the generated service URL when
they omit `url`. JWT profiles require `url`.

`ProfileFromEnvironment` reads `CONTREE_TOKEN` or `NEBIUS_API_KEY`,
`CONTREE_URL`, and the optional project aliases. It returns `false` unless the
token and URL are both present.

Client options applied to `NewClientFromProfile` override the saved URL and
project. Other options configure timeouts, retries, the HTTP client, and the
User-Agent identity.

## Retries, deadlines, and errors

Retries are disabled by default. `WithRetry(contree.DefaultRetryPolicy())`
enables retries for replayable, idempotent requests, including interrupted
response reads. HTTP 425 and 429 permit replay of otherwise unsafe operations;
`RetryUnsafe` opts into replaying other unsafe requests. Non-seekable request
bodies are never replayed. Invalid JSON and corrupt compressed data are not retried.

`RetryPolicy.MaxAttempts` includes the first attempt. One disables retries;
zero removes the attempt limit. Use a context deadline to bound unbounded retries.
The client timeout applies to each buffered attempt. Context cancellation also
interrupts polling, retry delays, and stream reads.

Use `errors.As` with `contree.APIError` to recognize normalized connection,
HTTP status, and SSE errors. `APIConnectionError` retains its cause for
`errors.Is`, including `context.Canceled` and `context.DeadlineExceeded`.

## Run a command

`SpawnInstance` returns the full `InstanceSpawnResponse`. Common options use ordinary Go values:

```go
locale := "C"
response, err := client.SpawnInstance(
    ctx,
    "wc -l < /work/data.txt",
    "tag:ubuntu:latest",
    contree.SpawnInstanceOptions{
        Shell:      true,
        Env:        map[string]*string{"LC_ALL": &locale},
        Cwd:        "/work",
        Timeout:    time.Minute,
        Disposable: true,
    },
)
if err != nil {
    return fmt.Errorf("spawn word-count command: %w", err)
}
fmt.Println(response)
```

Use `contree.SpawnInstanceOptions{}` for server defaults. `SpawnInstance` starts the instance
without waiting for execution to finish. Extract the operation ID with
`response.UUID.Value()` and check that it is present and non-empty before passing
it to `WaitOperation` or `FollowOperationEvents`.

Zero scalar values and nil collections or pointers omit their fields. Non-nil
empty maps and slices are sent as empty objects and arrays. `Shell`,
`Disposable`, `PreserveEnv`, and `PreserveCwd` default to `false` on the server.

Set `PreserveCwd` to save the initial working directory in the resulting image.
This requires `Disposable` to remain `false`. Later directory changes made by
the command do not change the saved value.

`Timeout` is a `time.Duration` for server execution. Zero uses the server default;
positive values round up to whole seconds. Negative values fail before sending
a request. The request context and client timeout still control the HTTP call.

Some options must distinguish omission from an explicit zero value:

```go
outputLimit := int64(0)
options := contree.SpawnInstanceOptions{
    Networking: &contree.InstanceNetworking{
        Enabled: contree.Some(false), // networking defaults to enabled
    },
    TruncateOutputAt: &outputLimit, // nil uses the default 1 MiB
}
```

`SpawnInstance` preserves all documented response fields, including `Files`,
`ResourcesLimits`, and `Result`. An absent, null, or empty UUID remains unchanged;
callers that need an operation ID must check it before use.

## Literal constants

Generated constants cover documented string values, including
`EventDataStreamEncodingBase64`, `OperationResponseKindImageImport`, and
`InspectImageGrepCaseSensitive`. Fields remain strings so clients can retain
new values added by the server.

## Optional values

Generated `Optional[T]` values preserve absent, explicit `null`, and present
JSON states. Use the generated `SpawnInstanceWithResponse` method when you need
explicit request values that `SpawnInstance` would omit:

```go
options := &contree.SpawnInstanceWithResponseOptions{
    Shell:   contree.Some(false),
    Env:     contree.Null[map[string]*string](),
    Timeout: contree.Some(int64(0)),
}
```

Use `contree.Null[T]()` only when the API distinguishes explicit JSON `null`
from omission.

Environment overrides use `map[string]*string`. Omit a key to inherit its value,
use `nil` to remove it, or point to a string to set it (including an empty string):

```go
empty := ""
options := contree.SpawnInstanceOptions{
    Env: map[string]*string{"REMOVE": nil, "EMPTY": &empty},
}
```

## Pagination and streams

`IterImages`, `IterFiles`, and `IterOperations` return `iter.Seq2[T, error]`.
Check the error inside the range loop:

```go
for image, err := range client.IterImages(ctx, &contree.IterImagesOptions{PageSize: 100}) {
    if err != nil {
        return fmt.Errorf("iterate images: %w", err)
    }
    id, _ := image.UUID.Value()
    fmt.Println(id)
}
```

Each traversal starts from the first page. Requests start only when iteration
begins. Invalid options and request failures yield a zero item and an error,
then stop. `break` stops fetching more pages.

`IterOperationEvents` and `FollowOperationEvents` return
`iter.Seq2[OperationEvent, error]`. Their response bodies close automatically
on completion, error, `break`, `return`, or panic. Each traversal opens a new
stream. The supplied context bounds its lifetime.

If you use `iter.Pull2` instead of a range loop, defer its `stop` function.

Byte downloads still return `io.ReadCloser`; callers must close those streams.
The client timeout applies only to buffered operations.

`FollowOperationEvents` reconnects from the last event ID. `WaitOperation`
reads the operation kind, follows instance events, and polls image imports every
500 milliseconds. It returns failed and cancelled responses unchanged. Unknown
kinds use events. A context deadline bounds the entire wait.

After a completion event, it polls until the API returns a terminal status.
The event stream stays open until completion, EOF, a transport error, or context
cancellation or an inactivity timeout. Gaps between payload events, including
periods with only ping/keepalive frames, do not trigger status checks or
reconnections.
Live and retained reads use the original context. `WaitOperationOptions` and
`FollowOperationEventsOptions` accept `IdleTimeout`, a `*float64` value in
seconds. Nil uses 15 seconds; zero disables the limit. Any incoming SSE frame,
including ping comments, renews this limit without extending the context
deadline. When it expires, the client closes the stream before probing status
and reconnecting.

To force polling for any operation:

```go
followEvents := false
operation, err := client.WaitOperation(ctx, operationID, contree.WaitOperationOptions{
    FollowEvents: &followEvents,
})
```

Set `FollowEvents` to a pointer to `true` to force events. Omit the options, or
leave the field nil, for automatic selection.

`DecodeChunk(event.Data)` returns bytes from typed or raw stream payloads.
`DecodeStream(payload)` returns text with invalid UTF-8 replaced. Unsupported
payloads and invalid base64 return empty output.

## Network policies

Use `CreateNetworkPolicy`, `ListNetworkPolicies`, `GetNetworkPolicy`, and
`DeleteNetworkPolicy` to manage destination allowlists. The corresponding tag
methods are `ListNetworkPolicyTags`, `GetNetworkPolicyTag`,
`SetNetworkPolicyTag`, and `DeleteNetworkPolicyTag`. Tag lookup returns the
binding from the HTTP 302 JSON response without following its redirect.

Requests still use `InstanceNetworking`. The `Networking` fields of
`InstanceSpawnResponse` and `OperationInstanceMetadata` now use
`InstanceNetworkingResponse`, which adds resolved policy UUIDs and optional
`EffectivePolicy`. Update code that explicitly assigns the old response type.

Selecting no policies allows all IPv4 and global-unicast IPv6 destinations.
Policies may contain CIDR, domain, and SNI rules. Selecting only policies with
all three groups empty denies all network traffic. Each `NetworkPolicySNIRule`
takes only a `Domain`. When the effective policy contains SNI rules, all TCP
connections to port 443 require a matching TLS server name.

Use `policy.SNI.Value()` and `item.Summary.SNI.Value()` to read the rules and
count. The second return value is false when an older server omits the field.
An empty list and a zero count both return true for presence.

## Files and images

`EnsureFile` accepts any `io.Reader`. It hashes and rewinds seekable readers,
including `*os.File`, then uploads only when the digest is absent remotely.
Non-seekable readers upload directly unless you pass a known SHA-256 digest.

`ResolveImage` accepts an image UUID, `tag:NAME`, or a bare tag. UUID values do
not cause a request.

## Model text formatting

`GrepMatch.AsText()` formats one grep row. `GrepResult.AsText()` formats all rows
in response order, including context separators. `DirectoryList.AsText()` returns
an `ls -l`-style table with UTC timestamps; `AsText(true)` returns paths only.
Nonempty grep and directory output ends with a newline. Check `Truncated`
separately on grep results.

These models, `StreamRepr`, `EventDataStream`, and `ClosableStreamRepr` implement
`fmt.Stringer`: `String()` delegates to the default `AsText()` format. Use
`fmt.Print(model)` to avoid adding another newline. Formatting preserves fields
and JSON serialization.

`ClosableStreamRepr` also supports `AsBytes()`, `NewClosableStreamReprFromText`,
and `NewClosableStreamReprFromBytes`. Omitted encoding means ASCII. Constructors
leave `Close` unset so the server default applies. Decoding preserves the
existing stream codec behavior for base64 and invalid UTF-8.

## Errors

Use `errors.As` with typed transport and status errors:

```go
var notFound *contree.NotFoundError
var statusError *contree.APIStatusError
switch {
case errors.As(err, &notFound):
    // Handle a missing resource.
case errors.As(err, &statusError):
    fmt.Println(statusError.StatusCode, statusError.RequestID)
case err != nil:
    return fmt.Errorf("call Contree API: %w", err)
}
```

## Test your code

`NewTestClient` returns a normal `*Client` and its offline `*MockTransport`.
Code that accepts `*Client` needs no test-specific interface. Configure each
generated operation with `Mock`, `MockError`, `MockStream`, or `MockHTTP`.
`CallsFor` records actual HTTP attempts, including helper calls and retries.

See [Testing Go code](testing.md) for complete examples.

See the [Go API reference](reference.md) for every exported type, function,
and method, generated from the Go source and its doc comments.

The package API is also available through
[pkg.go.dev](https://pkg.go.dev/github.com/nebius/contree-client/go/v1) after
the first Go module release.
