<?php

/**
 * Standalone error page.
 *
 * Used for configuration failures, unknown routes, method/CSRF rejections and
 * unexpected faults. It must never be given a stack trace, a filesystem path
 * or a secret: the message is operator-facing text only.
 *
 * @var int $pageStatus
 * @var string $pageHeading
 * @var string $pageMessage
 * @var string|null $pageBackUrl
 * @var string $pageBackLabel
 */

$statusCode = isset($pageStatus) ? (int) $pageStatus : 500;
$headingText = isset($pageHeading) ? (string) $pageHeading : 'Something went wrong';
$messageText = isset($pageMessage) ? (string) $pageMessage : 'The request could not be completed.';
$backUrl = isset($pageBackUrl) && is_string($pageBackUrl) ? $pageBackUrl : '';
$backLabel = isset($pageBackLabel) && is_string($pageBackLabel) ? $pageBackLabel : 'Back';
?>
<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex, nofollow">
<title><?= e($headingText) ?></title>
<link rel="stylesheet" href="<?= e(asset('assets/app.css')) ?>">
</head>
<body class="error-body">
<main class="error-wrap">
  <div class="card error-card">
    <p class="error-status">HTTP <?= e((string) $statusCode) ?></p>
    <h1><?= e($headingText) ?></h1>
    <p><?= e($messageText) ?></p>
    <?php if ($backUrl !== ''): ?>
      <p><a class="btn btn-primary" href="<?= e($backUrl) ?>"><?= e($backLabel) ?></a></p>
    <?php else: ?>
      <p><a class="btn btn-primary" href="<?= e(app_base_path() . '/') ?>">Reload</a></p>
    <?php endif; ?>
  </div>
</main>
</body>
</html>
