<?php

declare(strict_types=1);

namespace Vmbackup\Controllers;

use Vmbackup\ApiException;
use Vmbackup\Format;

/**
 * "Get support" (top bar and footer, every signed-in user): what to try first,
 * where to ask, how an administrator sends a support bundle, the exact version
 * to quote, this manager's release and how it is updated - and feedback. KB-051: community support, best effort.
 *
 *   GET  index.php?r=help
 *   POST index.php?r=help  -> the feedback form: the e-mail composed, to send from
 *                             the user's own mail program
 *
 * The manager sends nothing itself: the form composes the message (the kind, the
 * text, whether it may be used publicly, the version) and hands it back, to open
 * in a mail program or copy. The user sees exactly what is sent. Posted rather
 * than put in the address, so the text never reaches a web server's log.
 */
final class HelpController extends Controller
{
    /** The kinds of feedback, in the order the form offers them. */
    public const FEEDBACK_KINDS = [
        'problem' => 'Something is wrong',
        'feature' => "I'd like a feature",
        'question' => 'A question',
        'feedback' => 'General feedback',
        'appreciation' => 'Appreciation',
    ];
    public const FEEDBACK_MAX = 5000;

    public function index(): void
    {
        $this->requireAuth();
        $health = null;
        try {
            $health = $this->api->get('/health');
        } catch (ApiException) {
            $health = null;      // the page still helps without the backend
        }
        $healthRow = is_array($health) ? $health : [];
        // How it was installed and whether it is signed, behind the token (unlike
        // /health); read on this machine alone: the manager never asks anyone
        // whether a newer release exists.
        $release = null;
        try {
            $release = $this->api->get('/release');
        } catch (ApiException) {
            $release = null;
        }
        $code = is_array($healthRow['code'] ?? null) ? $healthRow['code'] : [];

        $feedback = null;
        $feedbackError = null;
        $draft = ['kind' => 'feedback', 'message' => '', 'public' => false];
        if ($this->isPost()) {
            $this->requirePost();
            $draft = [
                'kind' => $this->postString('kind'),
                'message' => trim($this->postRaw('message')),
                'public' => $this->postString('public') === '1',
            ];
            if (!array_key_exists($draft['kind'], self::FEEDBACK_KINDS)) {
                $feedbackError = 'Choose what kind of feedback it is.';
            } elseif ($draft['message'] === '') {
                $feedbackError = 'Write a few words: that is the feedback.';
            } elseif (mb_strlen($draft['message']) > self::FEEDBACK_MAX) {
                $feedbackError = 'That is longer than ' . self::FEEDBACK_MAX . ' characters: shorten it, or attach the rest to the e-mail.';
            } else {
                $feedback = self::composeFeedback(
                    $draft['kind'],
                    $draft['message'],
                    $draft['public'],
                    Format::str($healthRow, 'version', 'unknown'),
                    substr(Format::str($code, 'commit', ''), 0, 12),
                    $this->config->supportFeedbackEmail
                );
            }
        }

        $this->render('help', [
            'title' => 'Get support',
            'activeRoute' => 'help',
            'health' => $healthRow !== [] ? $healthRow : null,
            'release' => is_array($release) ? $release : null,
            'issuesUrl' => $this->config->supportIssuesUrl,
            'supportEmail' => $this->config->supportEmail,
            'dropboxUrl' => $this->config->supportDropboxUrl,
            'docsUrl' => $this->config->supportDocsUrl,
            'canBundle' => $this->auth->can('support.bundle'),
            'feedback' => $feedback,
            'feedbackError' => $feedbackError,
            'feedbackDraft' => $draft,
            'feedbackKinds' => self::FEEDBACK_KINDS,
            'feedbackEmail' => $this->config->supportFeedbackEmail,
        ]);
    }

    /**
     * The e-mail a piece of feedback becomes: subject, body, and a mailto: link
     * that opens it ('' when no support address is set). Line ends are CRLF in
     * the link, as mailto: wants (RFC 6068).
     *
     * @return array{subject: string, body: string, mailto: string}
     */
    public static function composeFeedback(
        string $kind,
        string $message,
        bool $public,
        string $version,
        string $commit,
        string $address
    ): array {
        $label = self::FEEDBACK_KINDS[$kind] ?? 'Feedback';
        $subject = '[Bootfact feedback] ' . $label;
        $body = implode("\n", [
            'Kind: ' . $label,
            'Public use: ' . ($public
                ? 'yes - may be quoted publicly, without my name, organisation, addresses or anything else that identifies me or my systems'
                : 'no - for the project only'),
            'Version: ' . $version . ($commit !== '' ? ' (code ' . $commit . ')' : ''),
            '',
            str_replace(["\r\n", "\r"], "\n", $message),
        ]);
        $mailto = $address === '' ? '' : 'mailto:' . $address
            . '?subject=' . rawurlencode($subject)
            . '&body=' . rawurlencode(str_replace("\n", "\r\n", $body));

        return ['subject' => $subject, 'body' => $body, 'mailto' => $mailto];
    }
}
