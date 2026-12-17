// @ts-check
import { defineConfig } from 'astro/config';
import starlight from '@astrojs/starlight';

// Served by GitHub Pages at https://tosun-si.github.io/duckless/
export default defineConfig({
	site: 'https://tosun-si.github.io',
	base: '/duckless',
	integrations: [
		starlight({
			title: 'DuckLess',
			logo: {
				light: './src/assets/duckless-logo-light.svg',
				dark: './src/assets/duckless-logo-dark.svg',
				replacesTitle: true,
			},
			head: [
				{ tag: 'meta', attrs: { property: 'og:image', content: 'https://tosun-si.github.io/duckless/duckless-social.png' } },
				{ tag: 'meta', attrs: { name: 'twitter:card', content: 'summary_large_image' } },
				{ tag: 'meta', attrs: { name: 'google-site-verification', content: '-xq5HYdfVG-eQKeQ2awJMq7AkMeWgp2nfCaw0m8chcg' } },
			],
			description:
				'Serverless DuckDB on Google Cloud: run SQL or your own code on a right-sized VM in your project, then tear it down.',
			social: [{ icon: 'github', label: 'GitHub', href: 'https://github.com/tosun-si/duckless' }],
			editLink: { baseUrl: 'https://github.com/tosun-si/duckless/edit/main/docs/' },
			lastUpdated: true,
			sidebar: [
				{
					label: 'Start here',
					items: [
						{ label: 'Why DuckLess', slug: 'start/why' },
						{ label: 'Quick start', slug: 'start/quickstart' },
					],
				},
				{
					label: 'Guides',
					items: [
						{ label: 'Writing jobs', slug: 'guides/writing-jobs' },
						{ label: 'A job per partition', slug: 'guides/fan-out' },
						{ label: 'Machines, Spot and spill', slug: 'guides/machines' },
						{ label: 'DuckLake tables', slug: 'guides/ducklake' },
						{ label: 'Reading BigQuery', slug: 'guides/bigquery' },
						{ label: 'Writing to BigQuery', slug: 'guides/bigquery-writes' },
						{ label: 'Python API', slug: 'guides/python-api' },
						{ label: 'Airflow and Cloud Composer', slug: 'guides/airflow' },
						{ label: 'Agent Skills', slug: 'guides/agent-skills' },
						{ label: 'Infrastructure', slug: 'guides/infrastructure' },
					],
				},
				{
					label: 'Reference',
					items: [
						{ label: 'CLI', slug: 'reference/cli' },
						{ label: 'Configuration', slug: 'reference/configuration' },
						{ label: 'Requirements', slug: 'reference/requirements' },
						{ label: 'Architecture', slug: 'reference/architecture' },
						{ label: 'Upgrading', slug: 'reference/upgrading' },
					],
				},
				{ label: 'Examples', slug: 'examples' },
				{ label: 'Benchmarks', slug: 'benchmarks' },
			],
		}),
	],
});
