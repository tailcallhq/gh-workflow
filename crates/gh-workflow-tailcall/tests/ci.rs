//! Generates this repository's own workflows. `autofix.yml` is left as it was:
//! it only reacts to `main`, so it never runs for this branch.
//!
//! Every job runs on the GitHub-hosted runner each workflow builder sets by
//! default (`ubuntu-latest`).

use gh_workflow_tailcall::generate::Generate;
use gh_workflow_tailcall::toolchain::Toolchain;
use gh_workflow_tailcall::*;

/// The branch these workflows release from.
const BRANCH: &str = "0.8.x";

#[test]
fn generate() {
    let ci = StandardWorkflow::default()
        .to_ci_workflow()
        .on(ci_event())
        .add_job("release-dry-run", release_dry_run_job())
        .add_job("release", release_job());
    Generate::new(ci).name("ci.yml").generate().unwrap();
}

/// `StandardWorkflow` only covers `main`; this branch needs its own CI.
fn ci_event() -> Event {
    Event::default()
        .push(Push::default().add_branch(BRANCH))
        .pull_request(
            PullRequest::default()
                .add_type(PullRequestType::Opened)
                .add_type(PullRequestType::Synchronize)
                .add_type(PullRequestType::Reopened)
                .add_branch(BRANCH),
        )
}

/// Shows on a pull request which crates and versions a merge would publish.
/// It has no registry token and cannot write to the repository.
fn release_dry_run_job() -> Job {
    release_steps(
        Job::new("Release Dry Run")
            .cond(Expression::new("github.event_name == 'pull_request'"))
            .permissions(
                Permissions::default()
                    .contents(Level::Read)
                    .pull_requests(Level::Read),
            ),
    )
}

/// Releases every push to the branch once the other jobs have passed. The rules
/// live in `.github/scripts/release.py`.
fn release_job() -> Job {
    let job = Job::new("Release")
        .add_needs("build")
        .add_needs("lint")
        .cond(Expression::new(format!(
            "github.event_name == 'push' && github.ref == 'refs/heads/{BRANCH}' && \
             github.repository == 'tailcallhq/gh-workflow'"
        )))
        .permissions(
            Permissions::default()
                .contents(Level::Write)
                .pull_requests(Level::Read),
        )
        // One release at a time, and never stop one halfway.
        .concurrency(
            Concurrency::new(Expression::new("release-${{ github.ref }}"))
                .cancel_in_progress(false),
        );
    release_steps(job).add_step(
        Step::new("Publish Release")
            .run("python3 .github/scripts/release.py publish")
            .add_env(("GH_TOKEN", "${{ secrets.GITHUB_TOKEN }}"))
            .add_env((
                "CARGO_REGISTRY_TOKEN",
                "${{ secrets.CARGO_REGISTRY_TOKEN }}",
            )),
    )
}

/// The steps both release jobs share. None of them publishes anything.
fn release_steps(job: Job) -> Job {
    // The plan needs every commit and tag since the last release.
    job.add_step(Step::checkout().add_with(("fetch-depth", 0)))
        .add_step(Toolchain::default().add_stable())
        .add_step(
            Step::new("Test Release Script")
                .run("python3 -m unittest discover -s .github/scripts -p 'test_*.py'"),
        )
        .add_step(
            Step::new("Plan Release")
                .run("python3 .github/scripts/release.py plan")
                .add_env(("GH_TOKEN", "${{ secrets.GITHUB_TOKEN }}")),
        )
        .add_step(Step::new("Check Crates").run("python3 .github/scripts/release.py check"))
}
