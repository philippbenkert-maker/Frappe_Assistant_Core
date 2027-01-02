import semanticRelease, { getLogger, resolveConfig, resolveEnvCi } from '@semantic-release/core';

const context = {
  cwd: process.cwd(),
  env: process.env,
  stdout: process.stdout,
  stderr: process.stderr,
};
context.envCi = resolveEnvCi(context);
context.logger = getLogger(context);

// Releases use the repository's existing .releaserc. Local runs are previews.
if (!context.envCi.isPr) {
  const publish = context.env.GITHUB_EVENT_NAME === 'push' && context.env.GITHUB_REF === 'refs/heads/main';
  const { options, plugins } = await resolveConfig(context, { dryRun: !publish }, { buildPlugins: true });
  context.options = options;
  await semanticRelease({ context, plugins });
}
