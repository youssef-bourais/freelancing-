# Google Maps Scraper Kit

A collection of tools and scripts designed to automate the scraping of business information from Google Maps, and enrichment with social media and contact details.

## Features


- **Google Maps Scraping**: Automated scraping of business locations and details.
- **Enrichment**:
  - Email extraction.
  - Instagram and Facebook profile identification.
  - Integration with Serper API for enriched data.
- **Automation Scripts**: Ready-to-use scripts for batch processing.

## Prerequisites

- Python 3
- [Playwright](https://playwright.dev/python/)

## Installation

1. Install required packages:
   ```bash
   pip install playwright
   ```
2. Install Playwright browsers:
   ```bash
   playwright install chromium
   ```

## Usage

The project includes various scripts to handle the scraping and enrichment pipeline. A central script for starting the process is `start.sh`.

Example:
```bash
bash start.sh "Sevilla, Spain"
```

### Core Components

- `engine/`: Core scraping engine and browser management logic.
- `scripts/`: Utility scripts for managing scraping tasks and updates.
- `enrich_serper.py`: Script to enrich scraped data using Serper API.
- `get_email_insta_fb_city.py`: Main entry point for scraping city-based business data, emails, and social profiles.

## Project Structure

- `engine/`: Contains the core logic for browsers, maps, and scraping.
- `scripts/`: Contains auxiliary scripts for pipeline management.
- `*.py`: Individual task-specific scripts for scraping and data processing.
- `*.sh`: Automation shell scripts.
- `[country]/`: Data directories for processed information.
