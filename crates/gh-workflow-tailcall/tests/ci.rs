//! Generates this branch's CI workflow. `autofix.yml` is left as it was: it
//! only reacts to `main`, so it never runs here.

use gh_workflow_tailcall::generate::Generate;
use gh_workflow_tailcall::*;

/// release-drafter v7.11.0
const RELEASE_DRAFTER: &str = "d1a19e60e81a7e650d00a7de9277f87e439117ea";
/// setup-rust-toolchain v1
const SETUP_RUST: &str = "166cdcfd11aee3cb47222f9ddb555ce30ddb9659";

#[test]
fn generate() {
    // `StandardWorkflow` only covers `main`; this branch needs its own events.
    let event = Event::default()
        .push(Push::default().add_branch("0.8.x"))
        .pull_request(
            PullRequest::default()
                .add_type(PullRequestType::Opened)
                .add_type(PullRequestType::Synchronize)
                .add_type(PullRequestType::Reopened)
                .add_branch("0.8.x"),
        );
    // Pushes run one at a time and in order, so an older commit can never be
    // released after a newer one. Pull requests do not wait.
    let ci = StandardWorkflow::default()
        .to_ci_workflow()
        .on(event)
        .concurrency(Concurrency::new(Expression::new(
            "ci-${{ github.event_name == 'push' && github.ref || github.run_id }}",
        )))
        .add_job("release", release_job())
        .add_job("release-dry-run", dry_run_job());
    Generate::new(ci).name("ci.yml").generate().unwrap();
}

/// Releases `gh-workflow` on every push to `0.8.x` once the other jobs passed.
fn release_job() -> Job {
    Job::new("Release")
        .add_needs("build")
        .add_needs("lint")
        .cond(Expression::new(
            "github.event_name == 'push' && github.ref == 'refs/heads/0.8.x' && \
             github.repository == 'tailcallhq/gh-workflow'",
        ))
        .permissions(
            Permissions::default()
                .contents(Level::Write)
                .pull_requests(Level::Read),
        )
        .add_step(Step::checkout())
        .add_step(
            Step::new("Setup Rust Toolchain")
                .uses("actions-rust-lang", "setup-rust-toolchain", SETUP_RUST)
                .add_with(("toolchain", "stable")),
        )
        .add_step(Step::new("Install cargo-edit").run("cargo install cargo-edit --locked"))
        .add_step(
            Step::new("Resolve Version")
                .uses("release-drafter", "release-drafter", RELEASE_DRAFTER)
                .id("release")
                .add_with(("commitish", "${{ github.sha }}"))
                .add_with(("dry-run", true)),
        )
        // The drafter cannot create this release itself: GitHub refuses
        // `GITHUB_TOKEN` a release on a commit whose workflow files differ from
        // the default branch, unless the tag already exists.
        // `--force` only matters when an earlier run pushed the tag and then
        // failed: a tag that has a release is never picked again.
        .add_step(
            Step::new("Publish GitHub Release")
                .run(
                    "git push --force origin \"HEAD:refs/tags/$TAG\"\n\
                     gh release create \"$TAG\" --verify-tag --latest=false --title \"$TAG\" --notes \"$NOTES\"",
                )
                .add_env(("GH_TOKEN", "${{ secrets.GITHUB_TOKEN }}"))
                .add_env(("TAG", "${{ steps.release.outputs.tag_name }}"))
                .add_env(("NOTES", "${{ steps.release.outputs.body }}")),
        )
        .add_step(
            Step::new("Publish to Crates.io")
                .run(
                    "cargo set-version -p gh-workflow \"$VERSION\"\n\
                     cargo publish -p gh-workflow --allow-dirty",
                )
                .add_env(("VERSION", "${{ steps.release.outputs.resolved_version }}"))
                .add_env((
                    "CARGO_REGISTRY_TOKEN",
                    "${{ secrets.CARGO_REGISTRY_TOKEN }}",
                )),
        )
}

/// TEMPORARY: evidence for the pull request, removed before review.
fn dry_run_job() -> Job {
    Job::new("Release Dry Run")
        .cond(Expression::new(
            "github.event_name == 'pull_request'",
        ))
        .permissions(
            Permissions::default()
                .contents(Level::Read)
                .pull_requests(Level::Read),
        )
        .add_step(Step::checkout())
        .add_step(
            Step::new("Setup Rust Toolchain")
                .uses("actions-rust-lang", "setup-rust-toolchain", SETUP_RUST)
                .add_with(("toolchain", "stable")),
        )
        .add_step(Step::new("Install cargo-edit").run("cargo install cargo-edit --locked"))
        .add_step(
            Step::new("Resolve Version")
                .uses("release-drafter", "release-drafter", RELEASE_DRAFTER)
                .id("release")
                .add_with(("commitish", "${{ github.sha }}"))
                .add_with(("dry-run", true)),
        )
        // The drafter cannot create this release itself: GitHub refuses
        // `GITHUB_TOKEN` a release on a commit whose workflow files differ from
        // the default branch, unless the tag already exists.
        .add_step(
            Step::new("Publish GitHub Release")
                .run(
                    "echo git push origin \"HEAD:refs/tags/$TAG\"\n\
                     echo gh release create \"$TAG\" --verify-tag --latest=false --title \"$TAG\" --notes \"$NOTES\"",
                )
                .add_env(("GH_TOKEN", "${{ secrets.GITHUB_TOKEN }}"))
                .add_env(("TAG", "${{ steps.release.outputs.tag_name }}"))
                .add_env(("NOTES", "${{ steps.release.outputs.body }}")),
        )
        .add_step(
            Step::new("Publish to Crates.io")
                .run(
                    "cargo set-version -p gh-workflow \"$VERSION\"\n\
                     cargo publish -p gh-workflow --allow-dirty --dry-run",
                )
                .add_env(("VERSION", "${{ steps.release.outputs.resolved_version }}")),
        )
}
